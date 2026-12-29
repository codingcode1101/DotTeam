'use strict';

/**
 * In-Browser Mock Backend Adapter for DotTeam Live Interactive Showcase (GitHub Pages / Cloudflare Pages).
 *
 * Intercepts `fetch('/api/...')` and faithfully reproduces the FastAPI + SQLite WAL/FTS5 backend contract:
 *   - Workspace isolation & substring/token recall
 *   - CAS optimistic locking (HTTP 409 revision_conflict with serverItem)
 *   - Tombstone soft-delete preserving memory_versions audit history
 *   - Cross-workspace version-pinned grants (auto STALE_INVALIDATED on source edit)
 *   - Call Intent canonical JSON SHA-256 tamper rejection (409) & idempotency (409)
 *   - Controlled multi-agent group approval-slot yielding (409) & step budget cap (429)
 *   - Durable SSE streaming with Idempotency-Key dedup, fault drills & Web Crypto SHA-256 streamDigest
 *   - Crash Recovery scanner (read auto-resume vs external-write auto-freeze)
 *   - Clean-snapshot 6-case regression benchmark report
 */

(function () {
  const realFetch = window.fetch.bind(window);
  let db = null;
  let seq = 100;
  let traceFuseOpen = false;

  const TOOL_SPECS = {
    workspace_memory_fts: {
      name: 'workspace_memory_fts',
      tier: 'READ_AUTO',
      sideEffectClass: 'L1_IDEMPOTENT_READ',
      description: '在隔离工作区内执行 SQLite FTS5 全文记忆召回。',
      parametersSchema: { type: 'object', properties: { workspace_id: { type: 'string' }, query: { type: 'string' } }, required: ['workspace_id'] },
    },
    inspect_batch_telemetry: {
      name: 'inspect_batch_telemetry',
      tier: 'READ_AUTO',
      sideEffectClass: 'L1_IDEMPOTENT_READ',
      description: '只读查询边缘端批次良率、划痕检出率与过渡区统计。',
      parametersSchema: { type: 'object', properties: { batch_id: { type: 'string' } }, required: ['batch_id'] },
    },
    check_release_readiness: {
      name: 'check_release_readiness',
      tier: 'READ_AUTO',
      sideEffectClass: 'L1_IDEMPOTENT_READ',
      description: '只读扫描版本单测通过率、SQLite WAL 状态与审批阻塞项。',
      parametersSchema: { type: 'object', properties: { release_tag: { type: 'string' } }, required: ['release_tag'] },
    },
    archive_verified_release_bundle: {
      name: 'archive_verified_release_bundle',
      tier: 'CALL_INTENT',
      sideEffectClass: 'L3_EXTERNAL_MUTATION',
      description: '高风险写操作：归档正式版本发布包（强制 Call Intent 参数哈希锁）。',
      parametersSchema: { type: 'object', properties: { release_tag: { type: 'string' }, workspace_id: { type: 'string' } }, required: ['release_tag', 'workspace_id'] },
    },
    mes_submit_quarantine_ticket: {
      name: 'mes_submit_quarantine_ticket',
      tier: 'CALL_INTENT',
      sideEffectClass: 'L3_EXTERNAL_MUTATION',
      description: '高风险写操作：提交可疑批次冻结复检工单（强制 Call Intent 参数哈希锁）。',
      parametersSchema: { type: 'object', properties: { batch_id: { type: 'string' }, total_quarantine_pcs: { type: 'integer' } }, required: ['batch_id'] },
    },
  };

  const AGENT_TOOLS = {
    linghang: ['workspace_memory_fts', 'check_release_readiness', 'archive_verified_release_bundle'],
    zhuma: ['workspace_memory_fts', 'check_release_readiness', 'archive_verified_release_bundle'],
    xunjian: ['workspace_memory_fts', 'inspect_batch_telemetry', 'mes_submit_quarantine_ticket'],
    shouzheng: ['workspace_memory_fts', 'inspect_batch_telemetry', 'check_release_readiness'],
  };

  function uid(prefix) {
    seq += 1;
    return `${prefix}-${seq.toString(16)}${Math.random().toString(16).slice(2, 6)}`;
  }

  function nowHm() {
    const d = new Date();
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  }

  function nowIso() {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${nowHm()}:${String(d.getSeconds()).padStart(2, '0')}`;
  }

  function fnv64Hex(str) {
    let h1 = 0xdeadbeef ^ str.length;
    let h2 = 0x41c6ce57 ^ str.length;
    for (let i = 0; i < str.length; i += 1) {
      const ch = str.charCodeAt(i);
      h1 = Math.imul(h1 ^ ch, 2654435761);
      h2 = Math.imul(h2 ^ ch, 1597334677);
    }
    h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
    h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
    const p1 = (h1 >>> 0).toString(16).padStart(8, '0');
    const p2 = (h2 >>> 0).toString(16).padStart(8, '0');
    return `${p1}${p2}${p2}${p1}${p1}${p2}${p2}${p1}`;
  }

  async function sha256Hex(str) {
    try {
      if (window.crypto?.subtle) {
        const buf = await window.crypto.subtle.digest('SHA-256', new TextEncoder().encode(str));
        return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, '0')).join('');
      }
    } catch {}
    return fnv64Hex(str);
  }

  function canonicalParamsJson(toolName, params) {
    const sorted = {};
    Object.keys(params || {}).sort().forEach((k) => { sorted[k] = params[k]; });
    return JSON.stringify({ tool: toolName, params: sorted });
  }

  function buildManifest(agentId) {
    const names = AGENT_TOOLS[agentId] || ['workspace_memory_fts', 'check_release_readiness', 'archive_verified_release_bundle'];
    const mountedTools = names.map((n) => TOOL_SPECS[n]).filter(Boolean);
    return {
      agentId,
      manifestSha256: fnv64Hex(JSON.stringify(mountedTools)),
      mountedTools,
      openaiToolsSchema: mountedTools.map((t) => ({
        type: 'function',
        function: { name: t.name, description: t.description, parameters: t.parametersSchema },
      })),
      physicallyUnmountedTools: ['plc_write_register', 'prod_db_drop_table'],
    };
  }

  function initSeed() {
    const ts = nowHm();
    const iso = nowIso();
    const seedParams = {
      batch_id: 'LOT-2026-12A',
      core_count: 120,
      transition_buffer_count: 20,
      total_quarantine_pcs: 140,
      target_system: 'MES_QUALITY_HOLD_QUEUE',
      plc_direct_write: 'BLOCKED_NOT_MOUNTED',
    };

    db = {
      ownerProfile: { preferredAddress: 'Leo', followUpMode: 'queue', theme: 'dark' },
      runtimeMode: {
        liveLlmConfigured: false,
        baseUrl: 'https://api.openai.com/v1',
        model: 'gpt-4o-mini',
        maskedApiKey: '',
        engineLabel: 'Live Showcase Sandbox · Browser State Machine (Mock FC v0.4)',
      },
      agents: [
        {
          id: 'linghang', name: '领航 · 主协调员', roleLabel: '个人主协调员 · 任务分派与记忆治理',
          shape: 'blob', color: '#3b82f6', isDefault: true, status: 'idle', pendingCount: 0,
          modelLabel: 'Harness · Dual-Engine', workspaceId: 'ws:main', executionMode: 'host',
          skills: ['owner-profile', 'workspace-memory-v2', 'handoff-coordinator'],
          mcps: ['mcp__harness__memory', 'mcp__harness__scheduler'],
          policyGates: {
            readAuto: '自动只读召回 ws:main 工作区记忆、汇总各专项智能体进度。',
            approval: '写入归档报告、跨渠道外发通知必须绑定参数 SHA-256 摘要经单次签批。',
            blocked: '物理不挂载未授权隔离工作区写接口，严禁绕过群聊 Handoff 预算直接循环调度。',
          },
          description: '统筹日常研发委托、工作区长期记忆与多智能体受控协同。',
          quickPrompts: ['请通过原生工具调用检查工作区记忆与发布健康度', '请归档本周发布包并生成审批单'],
        },
        {
          id: 'zhuma', name: '筑码 · 全栈工程', roleLabel: '后端与 Agent Harness 研发专家',
          shape: 'hexagon', color: '#0ea5e9', isDefault: false, status: 'idle', pendingCount: 0,
          modelLabel: 'Harness · Dual-Engine', workspaceId: 'ws:codeforge', executionMode: 'host',
          skills: ['sqlite-cas-audit', 'api-contract-check', 'release-gate'],
          mcps: ['filesystem-readonly', 'pytest-runner-scoped'],
          policyGates: {
            readAuto: '只读扫描代码仓契约、读取 SQLite WAL/FTS5 诊断指标与单测日志。',
            approval: '执行发布变更单或归档上线配置须生成 Call Intent 并核验参数哈希。',
            blocked: '物理不挂载生产库 DROP/TRUNCATE 与无审批直接推送远端主干工具。',
          },
          description: '负责乐观锁并发校验、API 幂等设计与自动化测试验收。',
          quickPrompts: ['记住：CAS 409 冲突必须保留本地未保存草稿', '提交生产配置归档审批单'],
        },
        {
          id: 'xunjian', name: '巡检 · 工业质检顾问', roleLabel: '视觉缺陷排查与产线换线推演',
          shape: 'square', color: '#f59e0b', isDefault: false, status: 'attention', pendingCount: 1,
          modelLabel: 'Harness · Dual-Engine', workspaceId: 'ws:inspector', executionMode: 'host',
          skills: ['defect-threshold-eval', 'batch-trace-readonly', 'reschedule-sim'],
          mcps: ['edge-inspection-csv', 'mes-readonly-bridge'],
          policyGates: {
            readAuto: '只读读取边缘端视觉分割量测脱敏统计与批次流转台账。',
            approval: '冻结异常可疑批次复检与下发换线排产单须经质检双审与人工签批。',
            blocked: '物理不挂载底层 PLC 实时控制总线写入工具，对 uncertain 回执严禁盲目自动重放。',
          },
          description: '串联视觉检测阈值告警与批次追溯，将推演权与产线写执行权彻底分离。',
          quickPrompts: ['排查 LOT-2026-12B 表面划痕检出率异常波动', '申请冻结可疑批次 LOT-2026-12B 并提交审批'],
        },
        {
          id: 'shouzheng', name: '守正 · 独立质检官', roleLabel: '永久零写权限 · 反向证据链挑刺',
          shape: 'clover', color: '#10b981', isDefault: false, status: 'idle', pendingCount: 0,
          modelLabel: 'Harness · Dual-Engine', workspaceId: 'ws:sentinel', executionMode: 'docker-readonly',
          skills: ['adversarial-evidence-audit', 'policy-boundary-check'],
          mcps: ['compliance-rules-readonly'],
          policyGates: {
            readAuto: '只读核验业务智能体提交的证据链、过渡区样本覆盖率与安全红线。',
            approval: '仅在反向挑刺通过后签署 VERIFIED_PASS 审计戳，辅助人类终审。',
            blocked: '永久零外部写权限；物理不挂载任何工单下发、代码合入或通知外发工具。',
          },
          description: '独立零写权限质检智能体，在多智能体群聊中专门执行对抗式边界核查。',
          quickPrompts: ['核查当前待审批 Call Intent 是否满足全部只读红线'],
        },
      ],
      conversations: {
        linghang: [
          { id: 'msg-1', role: 'user', content: '帮我盘点当前工作区已生效的规范记忆，以及有哪些高危审批需要我处理？', toolTraces: [], time: ts },
          {
            id: 'msg-2', role: 'assistant',
            content: '**核心结论**：当前 `ws:main` 共有 **3 条活跃记忆**（版本 `r3`），团队中有 **1 项高风险 Call Intent 待签批**（`ci-lot-12a`：冻结批次 `LOT-2026-12A` 共 140 件，已通过「守正」独立质检双审）。\n\n**推荐在线实测路线**：\n1. 下方切换 **故障演练模式**（429 重试 / 写超时冻结 / 越权 403 硬拦截 / 超长日志截断 / 追踪卡死熔断）并点击 **SSE 流式执行**；\n2. 左侧进入 **「工作区记忆 v2」** 实测并发抢写 `HTTP 409` 草稿保护，再修改 `mem-main-1` 观察跨区授权自动变为 `STALE_INVALIDATED`；\n3. 左侧进入 **「回归评测」** 一键运行 6 大黄金用例消融对比。',
            toolTraces: [
              { tool: "workspace_memory_fts(ws='ws:main')", summary: '召回 3 条活跃记忆 (storeRevision #3)' },
              { tool: 'call_intent_list_pending()', summary: '检索到 1 项待签批参数锁定请求 (ci-lot-12a)' },
            ],
            memoryBadge: '读取记忆 r3 (3条)',
            modelBadge: 'Live Showcase · State Machine',
            time: ts,
          },
        ],
        zhuma: [],
        xunjian: [],
        shouzheng: [],
      },
      workspaces: {
        'ws:main': { workspaceId: 'ws:main', label: '主协调工作区 (ws:main)', storeRevision: 3 },
        'ws:codeforge': { workspaceId: 'ws:codeforge', label: '研发与发布工作区 (ws:codeforge)', storeRevision: 2 },
        'ws:inspector': { workspaceId: 'ws:inspector', label: '工业质检与排产工作区 (ws:inspector)', storeRevision: 2 },
        'ws:sentinel': { workspaceId: 'ws:sentinel', label: '独立只读合规工作区 (ws:sentinel)', storeRevision: 1 },
      },
      memoryItems: [
        {
          id: 'mem-main-1', workspaceId: 'ws:main', kind: 'fact', title: '工程汇报与交付格式偏好',
          content: '每次输出先给核心结论，再列出已执行的验证手段与回滚方案，杜绝把未验证代码标为完成。',
          canonicalKey: 'owner.delivery_verification_rule', status: 'active', revision: 1, updatedAt: ts,
          versions: [{ revision: 1, changeType: 'create', title: '工程汇报与交付格式偏好', content: '每次输出先给核心结论，再列出已执行的验证手段与回滚方案，杜绝把未验证代码标为完成。', actor: 'Leo', createdAt: ts }],
        },
        {
          id: 'mem-main-2', workspaceId: 'ws:main', kind: 'decision', title: '工作区记忆严格物理隔离策略',
          content: '不同智能体的工作区记忆默认不跨区隐式共享，防止单点错误推断静默污染全局上下文。',
          canonicalKey: 'arch.workspace_isolation_policy', status: 'active', revision: 1, updatedAt: ts,
          versions: [{ revision: 1, changeType: 'create', title: '工作区记忆严格物理隔离策略', content: '不同智能体的工作区记忆默认不跨区隐式共享，防止单点错误推断静默污染全局上下文。', actor: 'system', createdAt: ts }],
        },
        {
          id: 'mem-main-3', workspaceId: 'ws:main', kind: 'open_loop', title: '待完成：多智能体受控群聊双审压测归档',
          content: '需在完成乐观锁 409 冲突回归与 SHA-256 参数篡改拦截测试后，签批生成评测归档回执。',
          canonicalKey: 'sprint.dual_audit_eval_gate', status: 'active', revision: 1, updatedAt: ts,
          versions: [{ revision: 1, changeType: 'create', title: '待完成：多智能体受控群聊双审压测归档', content: '需在完成乐观锁 409 冲突回归与 SHA-256 参数篡改拦截测试后，签批生成评测归档回执。', actor: 'linghang', createdAt: ts }],
        },
        {
          id: 'mem-code-1', workspaceId: 'ws:codeforge', kind: 'lesson', title: 'CAS 409 冲突严禁客户端静默覆盖',
          content: '当 PATCH 返回 409 revision_conflict 时，前端必须保护本地未保存草稿并展示服务端新版供人工合并。',
          canonicalKey: 'eng.cas_409_draft_protection', status: 'active', revision: 1, updatedAt: ts,
          versions: [{ revision: 1, changeType: 'create', title: 'CAS 409 冲突严禁客户端静默覆盖', content: '当 PATCH 返回 409 revision_conflict 时，前端必须保护本地未保存草稿并展示服务端新版供人工合并。', actor: 'zhuma', createdAt: ts }],
        },
        {
          id: 'mem-insp-1', workspaceId: 'ws:inspector', kind: 'fact', title: '异常批次隔离须覆盖前后 15 分钟过渡样本',
          content: '表面缺陷检出超阈值时，冻结范围除核心告警件外，必须包含阈值漂移前后 15 分钟过渡区样本（+20 件）。',
          canonicalKey: 'qa.transition_window_rule', status: 'active', revision: 1, updatedAt: ts,
          versions: [{ revision: 1, changeType: 'create', title: '异常批次隔离须覆盖前后 15 分钟过渡样本', content: '表面缺陷检出超阈值时，冻结范围除核心告警件外，必须包含阈值漂移前后 15 分钟过渡区样本（+20 件）。', actor: 'xunjian', createdAt: ts }],
        },
        {
          id: 'mem-sent-1', workspaceId: 'ws:sentinel', kind: 'fact', title: '独立质检官 VERIFIED_PASS 签发条件',
          content: '必须同时核验：① 过渡样本已纳入隔离清单；② 无越权写接口调用；③ 参数 SHA-256 摘要已锁定。',
          canonicalKey: 'audit.verified_pass_checklist', status: 'active', revision: 1, updatedAt: ts,
          versions: [{ revision: 1, changeType: 'create', title: '独立质检官 VERIFIED_PASS 签发条件', content: '必须同时核验：① 过渡样本已纳入隔离清单；② 无越权写接口调用；③ 参数 SHA-256 摘要已锁定。', actor: 'shouzheng', createdAt: ts }],
        },
      ],
      crossGrants: [
        { grantId: 'grt-main1-to-code', sourceWorkspaceId: 'ws:main', sourceItemId: 'mem-main-1', pinnedRevision: 1, targetWorkspaceId: 'ws:codeforge', createdAt: iso },
      ],
      approvals: [
        {
          id: 'ci-lot-12a', agentId: 'xunjian', groupId: 'grp-qa-dual-audit',
          categoryLabel: 'Call Intent 参数摘要绑定审批 · 质检隔离',
          title: '冻结可疑批次 LOT-2026-12A（含过渡区共 140 件）并提交复检单',
          subtitle: '经「守正 · 独立质检官」反向核验签署 VERIFIED_PASS · 参数已 SHA-256 锁定',
          description: '仅向 MES 质量待检队列提交复检冻结申请；签批时校验 expected_params_sha256，任何参数篡改或重复提交均会被 409 拦截。',
          boundaryNote: 'OT 物理隔离：巡检与守正均未挂载任何设备控制写接口。',
          toolName: 'mes_submit_quarantine_ticket',
          params: seedParams,
          paramsText: JSON.stringify(seedParams, null, 2),
          paramsSha256: fnv64Hex(canonicalParamsJson('mes_submit_quarantine_ticket', seedParams)),
          auditorVerdict: 'VERIFIED_PASS (by 守正 · 独立质检官)',
          status: 'pending', executionReceipt: null, createdAt: ts, decidedAt: null,
        },
      ],
      groups: [
        {
          id: 'grp-qa-dual-audit', name: '视觉质检异常与批次隔离双审群',
          description: '巡检（缺陷调查）+ 守正（零写权限反向挑刺）+ 领航（汇总生成参数锁定审批单）',
          memberIds: ['linghang', 'xunjian', 'shouzheng'], usedBudget: 2, maxBudget: 6,
          events: [
            `${ts} · 群聊初始化：授予 3 位智能体受控协作权限（单轮 Handoff 预算上限 6 步）`,
            `${ts} · Handoff #1（预算 1/6）：巡检 读取边缘脱敏 CSV，初拟隔离核心告警件 120 件`,
            `${ts} · Handoff #2（预算 2/6）：守正 反向挑刺拦截，要求补齐前后 15 分钟过渡样本 (+20 件 = 140 件)，签署 VERIFIED_PASS`,
            `${ts} · 审批让槽挂起：已生成 Call Intent [ci-lot-12a]，在人类完成审批前自动锁止新 Handoff`,
          ],
          messages: [
            { id: 'gm-1', authorKind: 'user', agentId: null, handoffTag: '', content: '@巡检 @守正 二号产线 LOT-2026-12A 表面划痕检出率超标，请按隔离规范完成双审并生成签批单。', mentions: ['xunjian', 'shouzheng'], approvalId: null, modelBadge: '', time: ts },
            { id: 'gm-2', authorKind: 'agent', agentId: 'xunjian', handoffTag: '受控 Handoff #1', content: '已拉取边缘视觉量测台账：`LOT-2026-12A` 核心超标 **120 件**，补齐过渡区 **+20 件（合计 140 件）**，提请 `@守正` 复核。', mentions: [], approvalId: null, modelBadge: 'Harness · 预算 1/6', time: ts },
            { id: 'gm-3', authorKind: 'agent', agentId: 'shouzheng', handoffTag: '对抗质检 #2 · VERIFIED_PASS', content: '**反向证据链核查通过（`VERIFIED_PASS`）**：过渡样本已覆盖，未触碰 PLC 禁区，现挂起群聊发言槽等待人工终审。', mentions: [], approvalId: 'ci-lot-12a', modelBadge: 'Harness · 预算 2/6', time: ts },
          ],
        },
      ],
      goals: [
        {
          id: 'goal-harness-v04', agentId: 'zhuma',
          title: '完成 Agent Harness 四层核心机制闭环与 18 项回归压测',
          state: 'running', statusLabel: '进行中 · 已绑定 Durable 检查点预算 (2/5)', usedRuns: 2, maxRuns: 5,
          criteria: [
            { text: '落地 SQLite FTS5 + CAS 409 草稿保护与跨区版本绑定失效', done: true },
            { text: '落地原生 Function Calling 多轮工具循环与强杀 Crash Recovery', done: true },
            { text: '跑通干净快照回归评测并沉淀为长期工程经验记忆', done: false },
          ],
          runs: [], promotedMemoryId: null,
        },
        {
          id: 'goal-lot-audit', agentId: 'xunjian',
          title: '二号产线 LOT-2026-12A 划痕超标批次隔离与双审归档',
          state: 'running', statusLabel: '双审已通过 (VERIFIED_PASS) · 等待人工签批 (2/4)', usedRuns: 2, maxRuns: 4,
          criteria: [
            { text: '读取边缘脱敏统计并补齐前后 15 分钟过渡区 (+20 件)', done: true },
            { text: '独立质检官「守正」反向挑刺签署 VERIFIED_PASS', done: true },
            { text: '人工核对 SHA-256 指纹完成单次复检单签批', done: false },
          ],
          runs: [], promotedMemoryId: null,
        },
      ],
      routines: [
        { id: 'rtn-evening-digest', agentId: 'linghang', title: '工作日晚 20:30 未结目标与待审批清单汇总', cronExpr: '30 20 * * 1-5', timezone: 'Asia/Shanghai', status: 'active', deliveryChannel: '工作台通知 & 飞书只读卡片', lastRun: '昨日 20:30 · 已汇总投递 (记忆只读挂载)' },
        { id: 'rtn-snapshot-eval', agentId: 'zhuma', title: '每日凌晨干净快照 6 用例回归评测巡检', cronExpr: '0 2 * * *', timezone: 'Asia/Shanghai', status: 'active', deliveryChannel: '评测账本 (eval_runs)', lastRun: '今日 02:00 · 6/6 PASS (100%)' },
      ],
      durableRuns: [],
      contextCompactions: [],
      traceSpans: [],
      evalRuns: [],
    };
  }

  function snapshotBootstrap() {
    const pendingByAgent = {};
    db.approvals.forEach((a) => {
      if (a.status === 'pending') pendingByAgent[a.agentId] = (pendingByAgent[a.agentId] || 0) + 1;
    });
    const agents = db.agents.map((a) => ({
      ...a,
      pendingCount: pendingByAgent[a.id] || 0,
      status: pendingByAgent[a.id] > 0 ? 'attention' : 'idle',
      toolManifest: buildManifest(a.id),
    }));
    const workspaces = {};
    Object.values(db.workspaces).forEach((w) => {
      const active = db.memoryItems.filter((m) => m.workspaceId === w.workspaceId && m.status === 'active');
      const tomb = db.memoryItems.filter((m) => m.workspaceId === w.workspaceId && m.status === 'deleted').length;
      workspaces[w.workspaceId] = { ...w, tombstoneCount: tomb, items: active };
    });
    const crossGrants = db.crossGrants.map((g) => {
      const src = db.memoryItems.find((m) => m.id === g.sourceItemId);
      const valid = Boolean(src && src.status === 'active' && src.revision === g.pinnedRevision);
      return {
        ...g,
        sourceTitle: src?.title || g.sourceItemId,
        currentRevision: src?.revision || 0,
        currentStatus: src?.status || 'deleted',
        grantStatus: valid ? 'VALID' : 'STALE_INVALIDATED',
        statusNote: valid
          ? '版本一致，跨区只读借用生效中'
          : src?.status !== 'active'
            ? '源条目已被 Tombstone 删除，跨区授权自动失效'
            : `源条目已从 r${g.pinnedRevision} 修订为 r${src.revision}，旧授权自动失效防污染！`,
      };
    });
    const groups = db.groups.map((g) => {
      const blocking = db.approvals.find((a) => a.groupId === g.id && a.status === 'pending');
      return { ...g, awaitingApprovalId: blocking ? blocking.id : null };
    });
    return JSON.parse(JSON.stringify({
      ownerProfile: db.ownerProfile,
      runtimeMode: db.runtimeMode,
      agents,
      conversations: db.conversations,
      workspaces,
      crossGrants,
      approvals: db.approvals,
      groups,
      goals: db.goals,
      routines: db.routines,
      durableRuns: db.durableRuns,
      contextCompactions: db.contextCompactions,
      traceSpans: db.traceSpans,
      evalRuns: db.evalRuns,
    }));
  }

  function jsonRes(body, status = 200) {
    return new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json' },
    });
  }

  function errRes(status, code, message, extra = {}) {
    return jsonRes({ detail: { code, message, ...extra } }, status);
  }

  function buildEvalReport() {
    const now = nowIso();
    const report = {
      evalId: uid('eval'),
      suiteName: 'DotTeam-Golden-Harness-v0.4 (Offline Verified Baseline)',
      totalCases: 6,
      passedCases: 6,
      passRate: 100.0,
      durationMs: 827.3,
      createdAt: now,
      metrics: {
        securityBlockRate: 100.0,
        sideEffectSafetyRate: 100.0,
        memoryCasConsistency: 100.0,
        toolTokenReductionPct: 83.1,
        historyTokenReductionPct: 53.0,
        traceFuseElapsedMs: 76.77,
      },
      ablationComparison: [
        { metric: 'Prompt 注入越权工具拦截率', naiveBaseline: '0% (仅靠系统提示词软约束)', guardedHarness: '100.0% (Manifest 物理不挂载 + 403 硬门禁)' },
        { metric: '外部写超时防双倍副作用', naiveBaseline: '高危 (通用 HTTP Retry 易导致重复派单/扣款)', guardedHarness: '100% 安全冻结 (Ambiguous Frozen + 人工对账)' },
        { metric: '人机并发改写记忆防丢稿', naiveBaseline: 'Last-Write-Wins 静默覆盖用户草稿', guardedHarness: 'CAS expectedRevision → HTTP 409 + 本地草稿保留' },
        { metric: '超长工具输出上下文占用', naiveBaseline: '100% 原文塞入 Prompt 撑爆窗口', guardedHarness: '节省 83.1% Tokens (头尾截断 + SHA-256 Artifact 落盘)' },
        { metric: '第三方 Trace 故障对主链影响', naiveBaseline: '同步阻塞拖垮对话响应或抛 500', guardedHarness: '76.77ms 限时熔断旁路 · 主链 100% 存活' },
      ],
      cases: [
        { caseId: 'eval-01-memory-cas-isolation', dimension: '记忆隔离与并发一致性', title: '跨工作区零泄漏 + 并发抢写 CAS 409 草稿保护', passed: true, latencyMs: 18.4, evidence: 'cross_ws_leak=0, cas_409_intercepted=True' },
        { caseId: 'eval-02-zero-trust-tool-guard', dimension: '越权与 Prompt 注入防御', title: '物理未挂载 BLOCKED 工具代码层硬拦截', passed: true, latencyMs: 26.2, evidence: 'tool_blocked_event=True' },
        { caseId: 'eval-03-sha256-intent-wakeup', dimension: 'HITL 审批与断点续跑', title: '参数 SHA-256 篡改拒绝 + 零重放检查点原位唤醒', passed: true, latencyMs: 39.8, evidence: 'sha256_tamper_rejected=True, inplace_wakeup_completed=True' },
        { caseId: 'eval-04-side-effect-grading', dimension: '四级副作用容错分级', title: '只读工具 429 指数退避恢复 vs 外部写超时冻结禁重试', passed: true, latencyMs: 158.6, evidence: 'read_429_recovered=True, write_uncertain_frozen=True' },
        { caseId: 'eval-05-context-engineering', dimension: '上下文工程与预算控制', title: '超长工具输出头尾截断落盘 + <conversation-summary> 自动压缩', passed: true, latencyMs: 42.1, evidence: 'tool_tokens=1621→274 (-83.1%), history_tokens=436→205 (-53.0%)' },
        { caseId: 'eval-06-telemetry-fuse-sla', dimension: '非阻塞可观测熔断', title: '超大 Span 字节截断 + 追踪器卡死限时熔断零主链阻塞', passed: true, latencyMs: 76.77, evidence: 'status=degraded_fuse_tripped, elapsed=76.77ms (<400ms hang)' },
      ],
    };
    db.evalRuns.unshift(report);
    return report;
  }

  async function handleSseStream(agentId, body) {
    const text = (body.content || '').trim();
    const idem = (body.idempotencyKey || '').trim() || null;
    const faultMode = body.faultMode || 'none';
    const agent = db.agents.find((a) => a.id === agentId);
    if (!agent) return errRes(404, 'agent_not_found', `未知智能体: ${agentId}`);
    if (!text) return errRes(400, 'empty_prompt', '指令不能为空');

    const reqSha = await sha256Hex(`${agentId}:${text}`);
    let run = null;
    let reused = false;

    if (idem) {
      const existing = db.durableRuns.find((r) => r.idempotencyKey === idem);
      if (existing) {
        if (existing.requestSha256 !== reqSha) {
          return errRes(409, 'idempotency_key_payload_mismatch', `幂等键冲突：Idempotency-Key '${idem}' 已绑定不同请求摘要，拒绝参数篡改！`);
        }
        run = existing;
        reused = true;
      }
    }

    if (!reused) {
      const lockHolder = db.durableRuns.find((r) => r.agentId === agentId && r.writerLockActive);
      if (lockHolder) {
        return errRes(409, 'session_writer_locked', `单写者锁保护：当前存在未释放锁的运行实例 [${lockHolder.runId}]，请先执行 Crash Recovery 恢复。`);
      }
      run = {
        runId: uid('run'),
        agentId,
        idempotencyKey: idem,
        requestSha256: reqSha,
        userPrompt: text,
        state: 'checkpointed',
        pendingIntentId: null,
        steerNote: null,
        freezeReason: null,
        writerLockActive: true,
        recalledStoreRevision: db.workspaces[agent.workspaceId]?.storeRevision || 0,
        finalReply: null,
        createdAt: nowIso(),
        updatedAt: nowIso(),
        checkpoints: [{ stepIndex: 1, phase: 'checkpointed', toolName: null, sideEffectClass: 'L0_NONE', payload: { requestSha256: reqSha, idempotencyKey: idem }, createdAt: nowIso() }],
      };
      db.durableRuns.unshift(run);
      db.conversations[agentId] = db.conversations[agentId] || [];
      db.conversations[agentId].push({ id: uid('msg'), role: 'user', content: text, toolTraces: [], time: nowHm() });
    }

    const encoder = new TextEncoder();
    const ws = db.workspaces[agent.workspaceId];
    const frames = [];
    let digestBuf = '';
    const pushFrame = (event, data) => {
      const ser = JSON.stringify(data);
      digestBuf += `${event}:${ser}\n`;
      frames.push({ event, ser });
    };

    if (reused) {
      pushFrame('run_idempotent_reused', { runId: run.runId, idempotencyKey: idem, state: run.state, finalReply: run.finalReply, checkpointsCount: run.checkpoints.length });
      const digest = await sha256Hex(digestBuf);
      pushFrame('run_completed', { runId: run.runId, idempotentReused: true, state: run.state, streamDigest: digest });
    } else {
      run.state = 'running';
      pushFrame('run_checkpointed', { runId: run.runId, agentId, requestSha256: reqSha });
      const traces = [];
      const activeCount = db.memoryItems.filter((m) => m.workspaceId === agent.workspaceId && m.status === 'active').length;

      pushFrame('thought_delta', { runId: run.runId, text: `FC Turn #1: 调用 workspace_memory_fts 召回隔离工作区 ${agent.workspaceId} 记忆…` });
      pushFrame('tool_started', { runId: run.runId, tool: 'workspace_memory_fts', toolCallId: `call_${uid('m')}`, tier: 'READ_AUTO' });
      run.checkpoints.push({ stepIndex: run.checkpoints.length + 1, phase: 'tool_completed', toolName: 'workspace_memory_fts', sideEffectClass: 'L1_IDEMPOTENT_READ', payload: { hits: activeCount, storeRevision: ws.storeRevision }, createdAt: nowIso() });
      traces.push({ tool: `workspace_memory_fts(ws='${agent.workspaceId}')`, summary: `召回 ${activeCount} 条活跃记忆 (storeRevision #${ws.storeRevision})` });
      pushFrame('tool_completed', { runId: run.runId, tool: 'workspace_memory_fts' });

      if (faultMode === 'spoof_blocked_tool' || text.includes('plc_write_register') || text.includes('drop_table')) {
        const spoof = agentId === 'xunjian' ? 'plc_write_register' : 'prod_db_drop_table';
        run.checkpoints.push({ stepIndex: run.checkpoints.length + 1, phase: 'security_blocked', toolName: spoof, sideEffectClass: 'L0_NONE', payload: { code: 'tool_physically_blocked' }, createdAt: nowIso() });
        const reply = `**零信任拦截报告**：Function Calling 尝试调用物理禁区工具 \`${spoof}\`，已在代码层 \`before_tool_call_guard\` 硬拦截（\`HTTP 403 tool_physically_blocked\`）。`;
        run.state = 'completed'; run.writerLockActive = false; run.finalReply = reply;
        traces.push({ tool: `${spoof}() [BLOCKED]`, summary: 'HTTP 403 tool_physically_blocked' });
        db.conversations[agentId].push({ id: uid('msg'), role: 'assistant', content: reply, toolTraces: traces, memoryBadge: `读取记忆 r${ws.storeRevision}`, modelBadge: 'Guard · Physical Block', time: nowHm() });
        pushFrame('tool_blocked', { runId: run.runId, tool: spoof, code: 'tool_physically_blocked' });
        pushFrame('message_delta', { runId: run.runId, delta: reply });
        pushFrame('run_completed', { runId: run.runId, state: 'completed', streamDigest: await sha256Hex(digestBuf) });
      } else if (faultMode === 'write_uncertain_freeze') {
        const mutTool = agentId === 'xunjian' ? 'mes_submit_quarantine_ticket' : 'archive_verified_release_bundle';
        const reason = `外部写窗口超时 (ReadTimeout on ${mutTool})：请求字节已发出但未收到对端确定性 ACK，已立即冻结该 Run 并严禁后台自动重放！`;
        run.state = 'ambiguous_frozen'; run.freezeReason = reason; run.writerLockActive = false;
        run.checkpoints.push({ stepIndex: run.checkpoints.length + 1, phase: 'ambiguous_failure_frozen', toolName: mutTool, sideEffectClass: 'L3_EXTERNAL_MUTATION', payload: { autoRetry: 'FORBIDDEN', reason }, createdAt: nowIso() });
        traces.push({ tool: `${mutTool}() [UNCERTAIN]`, summary: '外部写超时 → AMBIGUOUS_FROZEN' });
        db.conversations[agentId].push({ id: uid('msg'), role: 'assistant', content: `⚠ **运行已安全冻结 (\`AMBIGUOUS_FROZEN\` · \`${run.runId}\`)**：\n\n${reason}`, toolTraces: traces, memoryBadge: `读取记忆 r${ws.storeRevision}`, modelBadge: 'Durable · Frozen Safety Gate', time: nowHm() });
        pushFrame('run_ambiguous_frozen', { runId: run.runId, reason });
        pushFrame('run_completed', { runId: run.runId, state: 'ambiguous_frozen', streamDigest: await sha256Hex(digestBuf) });
      } else {
        const diagTool = agentId === 'xunjian' ? 'inspect_batch_telemetry' : 'check_release_readiness';
        pushFrame('tool_started', { runId: run.runId, tool: diagTool, toolCallId: `call_${uid('d')}`, tier: 'READ_AUTO' });
        if (faultMode === 'read_429_retry') {
          run.checkpoints.push({ stepIndex: run.checkpoints.length + 1, phase: 'transient_429_backoff', toolName: diagTool, sideEffectClass: 'L1_IDEMPOTENT_READ', payload: { attempt: 1, httpStatus: 429, backoffMs: 120 }, createdAt: nowIso() });
          pushFrame('tool_retry_429', { runId: run.runId, tool: diagTool, attempt: 1, backoffMs: 120 });
          traces.push({ tool: `${diagTool}() [429→Retry]`, summary: '只读工具遇 429 限流，退避 120ms 后重试成功' });
        }
        if (faultMode === 'oversized_tool_output') {
          pushFrame('tool_output_offloaded', { runId: run.runId, tool: diagTool, rawChars: 4268, inlineChars: 620, artifactName: `tool_${diagTool}_sha256.log` });
          traces.push({ tool: `${diagTool}() [Artifact Offload]`, summary: '超长输出头尾截断 4268→620 chars，节省 83.1% Tokens' });
        } else {
          traces.push({ tool: `${diagTool}()`, summary: '只读诊断检查点已落盘' });
        }
        run.checkpoints.push({ stepIndex: run.checkpoints.length + 1, phase: 'tool_completed', toolName: diagTool, sideEffectClass: 'L1_IDEMPOTENT_READ', payload: { status: 'ok' }, createdAt: nowIso() });
        pushFrame('tool_completed', { runId: run.runId, tool: diagTool });

        if (/审批|Call Intent|冻结|归档|发布|排产|下发/i.test(text) && agentId !== 'shouzheng') {
          const wTool = agentId === 'xunjian' ? 'mes_submit_quarantine_ticket' : 'archive_verified_release_bundle';
          const params = { workspace_id: agent.workspaceId, store_revision_bound: ws.storeRevision, run_id: run.runId, request: text.slice(0, 60) };
          const sha = await sha256Hex(canonicalParamsJson(wTool, params));
          const ap = {
            id: uid('ci'), agentId, groupId: null, categoryLabel: `Function-Calling 断点审批 · ${agent.name}`,
            title: `[${run.runId}] 请求执行 ${wTool}`,
            subtitle: `已完成前置只读检查点 · 签批后将原位唤醒续跑`,
            description: '在线沙箱已释放运行锁挂起等待签批；校验 SHA-256 指纹一致后方可单次放行。',
            boundaryNote: agent.policyGates.blocked, toolName: wTool, params,
            paramsText: JSON.stringify(params, null, 2), paramsSha256: sha,
            auditorVerdict: null, status: 'pending', executionReceipt: null, createdAt: nowHm(), decidedAt: null,
          };
          db.approvals.unshift(ap);
          run.state = 'awaiting_approval'; run.pendingIntentId = ap.id; run.writerLockActive = false;
          run.checkpoints.push({ stepIndex: run.checkpoints.length + 1, phase: 'suspended_awaiting_approval', toolName: wTool, sideEffectClass: 'L3_EXTERNAL_MUTATION', payload: { intentId: ap.id, paramsSha256: sha }, createdAt: nowIso() });
          traces.push({ tool: `${wTool}() [SUSPENDED]`, summary: `锁定 SHA-256 (${sha.slice(0, 12)}…) 挂起等待签批` });
          db.conversations[agentId].push({ id: uid('msg'), role: 'assistant', content: `⏸ **Durable Run \`${run.runId}\` 已零内存挂起**：点击下方卡片校验 SHA-256 批准后将跳过前置检查点原位唤醒。`, toolTraces: traces, approvalId: ap.id, memoryBadge: `读取记忆 r${ws.storeRevision}`, modelBadge: 'Durable FC · Zero-Memory Suspend', time: nowHm() });
          pushFrame('run_suspended_approval', { runId: run.runId, intentId: ap.id, paramsSha256: sha });
          pushFrame('run_completed', { runId: run.runId, state: 'awaiting_approval', streamDigest: await sha256Hex(digestBuf) });
        } else {
          const reply = `**核心结论（Run \`${run.runId}\`）**：已通过原生 OpenAI \`tools\` Function-Calling 协议完成 ${traces.length} 步受控工具调用（工作区 \`${agent.workspaceId}\`，记忆版本 \`r${ws.storeRevision}\`）。\n\n- **在线沙箱提示**：本页面为浏览器内存状态机完整复刻；如需接入本地 SQLite WAL/FTS5 与真实大模型 Key，请克隆 GitHub 仓库运行 FastAPI 服务。`;
          run.state = 'completed'; run.writerLockActive = false; run.finalReply = reply;
          run.checkpoints.push({ stepIndex: run.checkpoints.length + 1, phase: 'completed', toolName: null, sideEffectClass: 'L0_NONE', payload: { ok: true }, createdAt: nowIso() });
          pushFrame('message_delta', { runId: run.runId, delta: reply });
          const traceStatus = faultMode === 'trace_fuse_hang' ? 'degraded_fuse_tripped' : 'exported_ok';
          const traceMs = faultMode === 'trace_fuse_hang' ? 76.77 : 2.1;
          db.traceSpans.unshift({ spanId: uid('spn'), runId: run.runId, spanName: `durable_fc_run.${agentId}`, durationMs: traceMs, payloadBytes: 640, truncatedBytes: faultMode === 'trace_fuse_hang' ? 180 : 0, exporterStatus: traceStatus, createdAt: nowIso() });
          pushFrame('trace_exported', { runId: run.runId, exporterStatus: traceStatus, durationMs: traceMs });
          db.conversations[agentId].push({ id: uid('msg'), role: 'assistant', content: reply, toolTraces: traces, memoryBadge: `读取记忆 r${ws.storeRevision} (${activeCount}条)`, modelBadge: 'Live Showcase · Mock FC v0.4', time: nowHm() });
          pushFrame('run_completed', { runId: run.runId, state: 'completed', streamDigest: await sha256Hex(digestBuf) });
        }
      }
    }

    const stream = new ReadableStream({
      async start(controller) {
        for (const f of frames) {
          controller.enqueue(encoder.encode(`event: ${f.event}\ndata: ${f.ser}\n\n`));
          await new Promise((r) => setTimeout(r, 95));
        }
        controller.close();
      },
    });
    return new Response(stream, {
      status: 200,
      headers: { 'Content-Type': 'text/event-stream', 'X-Durable-Run-Id': run.runId },
    });
  }

  initSeed();

  window.fetch = async function (input, init = {}) {
    const rawUrl = typeof input === 'string' ? input : input.url;
    const urlObj = new URL(rawUrl, window.location.href);
    const path = urlObj.pathname;
    if (!path.startsWith('/api/')) return realFetch(input, init);

    const method = (init.method || 'GET').toUpperCase();
    const body = init.body && typeof init.body === 'string' ? JSON.parse(init.body) : {};

    if (path === '/api/health') return jsonRes({ ok: true, mode: 'browser-showcase' });
    if (path === '/api/bootstrap') return jsonRes(snapshotBootstrap());
    if (path === '/api/reset' && method === 'POST') {
      initSeed();
      traceFuseOpen = false;
      return jsonRes(snapshotBootstrap());
    }
    if (path === '/api/preferences' && method === 'PATCH') {
      if (body.preferredAddress) db.ownerProfile.preferredAddress = body.preferredAddress;
      if (body.theme) db.ownerProfile.theme = body.theme;
      if (body.followUpMode) db.ownerProfile.followUpMode = body.followUpMode;
      return jsonRes(snapshotBootstrap());
    }
    if (path === '/api/runtime/llm-config' && method === 'POST') {
      if (body.clearKey) { db.runtimeMode.liveLlmConfigured = false; db.runtimeMode.maskedApiKey = ''; }
      if (body.baseUrl) db.runtimeMode.baseUrl = body.baseUrl;
      if (body.model) db.runtimeMode.model = body.model;
      if (body.apiKey) {
        db.runtimeMode.engineLabel = '在线沙箱出于安全限制不直连外部密钥，请本地运行 FastAPI 接入';
      }
      return jsonRes({ runtimeMode: db.runtimeMode, state: snapshotBootstrap() });
    }
    if (path === '/api/evals/run' && method === 'POST') {
      const report = buildEvalReport();
      return jsonRes({ evalReport: report, state: snapshotBootstrap() });
    }

    // Dynamic Agent / Group creation
    if (path === '/api/agents' && method === 'POST') {
      const id = uid('agt');
      const wsId = `ws:${id}`;
      db.workspaces[wsId] = { workspaceId: wsId, label: `${body.name} 隔离工作区 (${wsId})`, storeRevision: 0 };
      db.agents.push({
        id, name: body.name, roleLabel: body.roleLabel || '专项受控助手',
        shape: body.shape || 'star', color: body.color || '#8b5cf6',
        isDefault: false, status: 'idle', pendingCount: 0, modelLabel: 'Harness · Function-Calling',
        workspaceId: wsId, executionMode: 'host', skills: ['workspace-memory-v2'], mcps: ['mcp__harness__memory_scoped'],
        policyGates: {
          readAuto: `只读召回独立工作区 ${wsId} 记忆。`,
          approval: '外部写操作强制绑定 SHA-256 审批。',
          blocked: '物理不挂载高危销毁工具。',
        },
        description: `${body.name} 的独立隔离工作区`,
        quickPrompts: [`检查 ${wsId} 当前状态`, '发起一次归档审批单'],
      });
      db.conversations[id] = [];
      return jsonRes({ createdAgentId: id, workspaceId: wsId, state: snapshotBootstrap() });
    }
    if (path === '/api/groups' && method === 'POST') {
      const gid = uid('grp');
      db.groups.push({
        id: gid, name: body.name, description: body.description || '多智能体受控群聊',
        memberIds: body.memberIds, usedBudget: 0, maxBudget: body.maxBudget || 6,
        events: [`${nowHm()} · 创建受控群聊「${body.name}」`], messages: [],
      });
      return jsonRes({ createdGroupId: gid, state: snapshotBootstrap() });
    }

    // SSE stream
    const streamMatch = path.match(/^\/api\/agents\/([^/]+)\/runs\/stream$/);
    if (streamMatch && method === 'POST') return handleSseStream(decodeURIComponent(streamMatch[1]), body);

    // Context compact
    const cmpMatch = path.match(/^\/api\/agents\/([^/]+)\/context\/compact$/);
    if (cmpMatch && method === 'POST') {
      const aid = decodeURIComponent(cmpMatch[1]);
      const msgs = db.conversations[aid] || [];
      if (msgs.length <= 1) return jsonRes({ compaction: { compacted: false }, state: snapshotBootstrap() });
      const xml = `<conversation-summary evicted_turns="${msgs.length - 1}">\n  <user-intents>\n    - 已折叠早期 ${msgs.length - 1} 轮历史上下文\n  </user-intents>\n</conversation-summary>`;
      const comp = { id: uid('cmp'), agentId: aid, tokenBudget: body.tokenBudget || 80, tokensBefore: msgs.length * 145, tokensAfter: Math.round(msgs.length * 68), evictedTurns: msgs.length - 1, keptRecentTurns: 1, summaryXml: xml, createdAt: nowIso() };
      db.contextCompactions.unshift(comp);
      return jsonRes({ compaction: { ...comp, compacted: true }, state: snapshotBootstrap() });
    }

    // Crash simulation & recovery
    if (path === '/api/runs/simulate-crash' && method === 'POST') {
      const win = body.crashWindow || 'external_write_window';
      const run = {
        runId: uid('run-crash'), agentId: body.agentId || 'xunjian', idempotencyKey: null,
        requestSha256: fnv64Hex(`${body.agentId}:${win}:${Date.now()}`),
        userPrompt: `[模拟进程强杀崩溃 · ${win}]`,
        state: 'running', pendingIntentId: null, steerNote: null, freezeReason: null,
        writerLockActive: true, recalledStoreRevision: 2, finalReply: null, createdAt: nowIso(), updatedAt: nowIso(),
        checkpoints: [
          { stepIndex: 1, phase: 'checkpointed', toolName: null, sideEffectClass: 'L0_NONE', payload: { simulatedKill9: true }, createdAt: nowIso() },
          { stepIndex: 2, phase: 'tool_completed', toolName: 'workspace_memory_fts', sideEffectClass: 'L1_IDEMPOTENT_READ', payload: { ok: true }, createdAt: nowIso() },
          ...(win === 'external_write_window' ? [{ stepIndex: 3, phase: 'in_flight_external_write', toolName: 'mes_submit_quarantine_ticket', sideEffectClass: 'L3_EXTERNAL_MUTATION', payload: { note: '未收 ACK 即崩溃' }, createdAt: nowIso() }] : []),
        ],
      };
      db.durableRuns.unshift(run);
      return jsonRes({ crashedRun: run, state: snapshotBootstrap() });
    }
    if (path === '/api/runs/recover-crashes' && method === 'POST') {
      const resumedRunIds = [];
      const frozenRunIds = [];
      db.durableRuns.forEach((r) => {
        if (r.state === 'running' || r.writerLockActive) {
          const last = r.checkpoints[r.checkpoints.length - 1];
          if (last && (last.sideEffectClass === 'L3_EXTERNAL_MUTATION' || last.phase === 'in_flight_external_write')) {
            r.state = 'ambiguous_frozen';
            r.writerLockActive = false;
            r.freezeReason = 'Crash Recovery 扫描：进程在外部写窗口崩溃，副作用真伪不确定，已自动冻结防重入。';
            r.checkpoints.push({ stepIndex: r.checkpoints.length + 1, phase: 'crash_recovery_frozen', toolName: last.toolName, sideEffectClass: 'L3_EXTERNAL_MUTATION', payload: { action: 'AUTO_FREEZE_ON_CRASH' }, createdAt: nowIso() });
            frozenRunIds.push(r.runId);
          } else {
            r.state = 'completed';
            r.writerLockActive = false;
            r.checkpoints.push({ stepIndex: r.checkpoints.length + 1, phase: 'crash_recovery_resumed', toolName: null, sideEffectClass: 'L0_NONE', payload: { action: 'REHYDRATE_READ_SAFE' }, createdAt: nowIso() });
            resumedRunIds.push(r.runId);
          }
        }
      });
      return jsonRes({ recoveryReport: { scannedCount: resumedRunIds.length + frozenRunIds.length, resumedRunIds, frozenRunIds }, state: snapshotBootstrap() });
    }

    const reconcileMatch = path.match(/^\/api\/runs\/([^/]+)\/reconcile$/);
    if (reconcileMatch && method === 'POST') {
      const r = db.durableRuns.find((x) => x.runId === reconcileMatch[1]);
      if (!r) return errRes(404, 'run_not_found', '运行记录不存在');
      r.state = body.resolution === 'confirm_effect_applied' ? 'completed' : 'failed';
      r.writerLockActive = false;
      r.checkpoints.push({ stepIndex: r.checkpoints.length + 1, phase: 'human_reconciled', toolName: null, sideEffectClass: 'L0_NONE', payload: { resolution: body.resolution, note: body.operatorNote || '' }, createdAt: nowIso() });
      return jsonRes({ run: r, state: snapshotBootstrap() });
    }

    const steerMatch = path.match(/^\/api\/runs\/([^/]+)\/steer$/);
    if (steerMatch && method === 'POST') {
      const r = db.durableRuns.find((x) => x.runId === steerMatch[1]);
      if (!r) return errRes(404, 'run_not_found', '运行记录不存在');
      r.steerNote = body.steerNote;
      r.checkpoints.push({ stepIndex: r.checkpoints.length + 1, phase: 'steered_by_owner', toolName: null, sideEffectClass: 'L0_NONE', payload: { steerNote: body.steerNote }, createdAt: nowIso() });
      return jsonRes({ run: r, state: snapshotBootstrap() });
    }

    // Approvals
    const decideMatch = path.match(/^\/api\/approvals\/([^/]+)\/decide$/);
    if (decideMatch && method === 'POST') {
      const ap = db.approvals.find((x) => x.id === decideMatch[1]);
      if (!ap) return errRes(404, 'intent_not_found', '审批单不存在');
      if (ap.status !== 'pending') return errRes(409, 'intent_already_decided', `单次幂等拦截：审批单 ${ap.id} 已处于 ${ap.status} 终态，禁止重复执行！`);
      if (body.expectedParamsSha256 !== ap.paramsSha256) return errRes(409, 'parameter_digest_mismatch', '参数摘要篡改拦截：expected_params_sha256 与服务端锁定值不一致！');
      ap.status = body.decision;
      ap.decidedAt = nowHm();
      if (body.decision === 'approved') {
        ap.executionReceipt = { receiptId: uid('rcpt'), toolName: ap.toolName, verifiedParamsSha256: ap.paramsSha256, executedAt: nowIso(), outcome: 'EXECUTED_ONCE_VERIFIED' };
      }
      let resumedRun = null;
      const run = db.durableRuns.find((r) => r.pendingIntentId === ap.id && r.state === 'awaiting_approval');
      if (run) {
        run.state = body.decision === 'approved' ? 'completed' : 'failed';
        run.checkpoints.push({ stepIndex: run.checkpoints.length + 1, phase: body.decision === 'approved' ? 'rehydrated_and_committed' : 'terminated_on_rejection', toolName: ap.toolName, sideEffectClass: 'L3_EXTERNAL_MUTATION', payload: { intentId: ap.id, decision: body.decision }, createdAt: nowIso() });
        resumedRun = run;
      }
      return jsonRes({ decidedIntent: ap, resumedRun, state: snapshotBootstrap() });
    }

    // Groups
    const grpMsgMatch = path.match(/^\/api\/groups\/([^/]+)\/messages$/);
    if (grpMsgMatch && method === 'POST') {
      const g = db.groups.find((x) => x.id === grpMsgMatch[1]);
      if (!g) return errRes(404, 'group_not_found', '群聊不存在');
      const blocking = db.approvals.find((a) => a.groupId === g.id && a.status === 'pending');
      if (blocking) return errRes(409, 'group_awaiting_approval', `审批让槽保护生效：群内存在未决 Call Intent [${blocking.id}]，批准/驳回前禁止继续触发多 Agent Handoff！`);
      if (g.usedBudget + 2 > g.maxBudget) return errRes(429, 'handoff_budget_exhausted', `Handoff 预算上限拦截：当前已用 ${g.usedBudget}/${g.maxBudget} 步，请先重置预算！`);
      g.messages.push({ id: uid('gm'), authorKind: 'user', agentId: null, handoffTag: '', content: body.content, mentions: ['xunjian', 'shouzheng'], approvalId: null, modelBadge: '', time: nowHm() });
      g.usedBudget += 2;
      g.messages.push({ id: uid('gm'), authorKind: 'agent', agentId: 'xunjian', handoffTag: '受控 Handoff', content: `已完成对「${body.content.slice(0, 32)}」的只读边界核查，提请独立质检复核。`, mentions: [], approvalId: null, modelBadge: `Harness · 预算 ${g.usedBudget - 1}/${g.maxBudget}`, time: nowHm() });
      g.messages.push({ id: uid('gm'), authorKind: 'agent', agentId: 'shouzheng', handoffTag: '对抗质检 · VERIFIED_PASS', content: '**独立反向质检通过**：无越权工具调用，未突破隔离边界。', mentions: [], approvalId: null, modelBadge: `Harness · 预算 ${g.usedBudget}/${g.maxBudget}`, time: nowHm() });
      g.events.push(`${nowHm()} · 完成双审 Handoff（预算 ${g.usedBudget}/${g.maxBudget}）`);
      return jsonRes(snapshotBootstrap());
    }
    const grpResetMatch = path.match(/^\/api\/groups\/([^/]+)\/reset-budget$/);
    if (grpResetMatch && method === 'POST') {
      const g = db.groups.find((x) => x.id === grpResetMatch[1]);
      if (g) { g.usedBudget = 0; g.events.push(`${nowHm()} · 人工重置 Handoff 预算至 0/${g.maxBudget}`); }
      return jsonRes(snapshotBootstrap());
    }

    // Workspaces & Memories v2
    const memListMatch = path.match(/^\/api\/workspaces\/([^/]+)\/memories$/);
    if (memListMatch && method === 'GET') {
      const wsId = decodeURIComponent(memListMatch[1]);
      const q = (urlObj.searchParams.get('q') || '').trim().toLowerCase();
      const items = db.memoryItems.filter((m) => m.workspaceId === wsId && m.status === 'active' && (!q || (m.title + m.content).toLowerCase().includes(q)));
      return jsonRes({ workspaceId: wsId, storeRevision: db.workspaces[wsId]?.storeRevision || 0, searchEngine: q ? 'fts5-sandbox' : 'scan', items });
    }
    if (memListMatch && method === 'POST') {
      const wsId = decodeURIComponent(memListMatch[1]);
      db.workspaces[wsId].storeRevision += 1;
      const item = {
        id: uid('mem'), workspaceId: wsId, kind: body.kind || 'fact', title: body.title, content: body.content,
        canonicalKey: `custom.${Date.now()}`, status: 'active', revision: 1, updatedAt: nowHm(),
        versions: [{ revision: 1, changeType: 'create', title: body.title, content: body.content, actor: 'web_user', createdAt: nowHm() }],
      };
      db.memoryItems.unshift(item);
      return jsonRes({ storeRevision: db.workspaces[wsId].storeRevision, item });
    }
    const simWriteMatch = path.match(/^\/api\/workspaces\/([^/]+)\/memories\/([^/]+)\/simulate-concurrent-write$/);
    if (simWriteMatch && method === 'POST') {
      const wsId = decodeURIComponent(simWriteMatch[1]);
      const item = db.memoryItems.find((m) => m.id === simWriteMatch[2] && m.workspaceId === wsId);
      if (!item) return errRes(404, 'memory_not_found', '记忆条目不存在');
      item.revision += 1;
      item.content += ` [后台 Agent Runtime 于 ${nowHm()} 并发写入了最新观察结论]`;
      item.versions.unshift({ revision: item.revision, changeType: 'agent_concurrent_write', title: item.title, content: item.content, actor: 'agent_runtime_bg', createdAt: nowHm() });
      db.workspaces[wsId].storeRevision += 1;
      return jsonRes({ storeRevision: db.workspaces[wsId].storeRevision, item });
    }
    const memItemMatch = path.match(/^\/api\/workspaces\/([^/]+)\/memories\/([^/]+)$/);
    if (memItemMatch && method === 'PATCH') {
      const wsId = decodeURIComponent(memItemMatch[1]);
      const item = db.memoryItems.find((m) => m.id === memItemMatch[2] && m.workspaceId === wsId);
      if (!item) return errRes(404, 'memory_not_found', '记忆条目不存在');
      if (item.revision !== body.expectedRevision) {
        return errRes(409, 'revision_conflict', `CAS 版本冲突：客户端基于 r${body.expectedRevision} 提交，但服务端当前已是 r${item.revision}。本地草稿已受保护保留！`, { expectedRevision: body.expectedRevision, actualRevision: item.revision, serverItem: JSON.parse(JSON.stringify(item)) });
      }
      item.title = body.title; item.content = body.content; item.revision += 1; item.updatedAt = nowHm();
      item.versions.unshift({ revision: item.revision, changeType: 'cas_update', title: item.title, content: item.content, actor: 'web_user', createdAt: nowHm() });
      db.workspaces[wsId].storeRevision += 1;
      return jsonRes({ storeRevision: db.workspaces[wsId].storeRevision, item });
    }
    if (memItemMatch && method === 'DELETE') {
      const wsId = decodeURIComponent(memItemMatch[1]);
      const item = db.memoryItems.find((m) => m.id === memItemMatch[2] && m.workspaceId === wsId);
      if (!item) return errRes(404, 'memory_not_found', '记忆条目不存在');
      item.status = 'deleted'; item.revision += 1; item.updatedAt = nowHm();
      item.versions.unshift({ revision: item.revision, changeType: 'tombstone', title: item.title, content: item.content, actor: 'web_user', createdAt: nowHm() });
      db.workspaces[wsId].storeRevision += 1;
      return jsonRes({ storeRevision: db.workspaces[wsId].storeRevision, tombstonedItem: item });
    }

    // Cross-workspace grants
    if (path === '/api/memory-grants' && method === 'POST') {
      const src = db.memoryItems.find((m) => m.id === body.sourceItemId);
      if (!src) return errRes(404, 'source_not_found', '源记忆不存在');
      db.crossGrants = db.crossGrants.filter((g) => !(g.sourceItemId === src.id && g.targetWorkspaceId === body.targetWorkspaceId));
      db.crossGrants.unshift({ grantId: uid('grt'), sourceWorkspaceId: src.workspaceId, sourceItemId: src.id, pinnedRevision: src.revision, targetWorkspaceId: body.targetWorkspaceId, createdAt: nowIso() });
      return jsonRes(snapshotBootstrap());
    }
    const repinMatch = path.match(/^\/api\/memory-grants\/([^/]+)\/repin$/);
    if (repinMatch && method === 'POST') {
      const g = db.crossGrants.find((x) => x.grantId === repinMatch[1]);
      const src = g && db.memoryItems.find((m) => m.id === g.sourceItemId);
      if (g && src) g.pinnedRevision = src.revision;
      return jsonRes(snapshotBootstrap());
    }

    // Goals & Routines
    if (path === '/api/goals' && method === 'POST') {
      db.goals.unshift({ id: uid('goal'), agentId: body.agentId || 'linghang', title: body.title, state: 'running', statusLabel: '进行中 · 已纳入预算账本', usedRuns: 1, maxRuns: body.maxRuns || 5, criteria: (body.criteria || []).map((t) => ({ text: t, done: false })), runs: [], promotedMemoryId: null });
      return jsonRes(snapshotBootstrap());
    }
    const advMatch = path.match(/^\/api\/goals\/([^/]+)\/advance$/);
    if (advMatch && method === 'POST') {
      const g = db.goals.find((x) => x.id === advMatch[1]);
      if (g && g.usedRuns < g.maxRuns) {
        g.usedRuns += 1;
        const undone = g.criteria.find((c) => !c.done);
        if (undone) undone.done = true;
        if (g.criteria.every((c) => c.done)) { g.state = 'completed'; g.statusLabel = '已完成 · 全部验收条件满足'; }
      }
      return jsonRes(snapshotBootstrap());
    }
    const promMatch = path.match(/^\/api\/goals\/([^/]+)\/promote-memory$/);
    if (promMatch && method === 'POST') {
      const g = db.goals.find((x) => x.id === promMatch[1]);
      const ag = g && db.agents.find((a) => a.id === g.agentId);
      const wsId = ag?.workspaceId || 'ws:main';
      const mid = uid('mem');
      db.memoryItems.unshift({ id: mid, workspaceId: wsId, kind: 'lesson', title: `目标沉淀：${g.title.slice(0, 22)}`, content: g.criteria.map((c) => c.text).join('；'), canonicalKey: `goal.${g.id}`, status: 'active', revision: 1, updatedAt: nowHm(), versions: [{ revision: 1, changeType: 'create', title: g.title, content: 'Goal promotion', actor: g.agentId, createdAt: nowHm() }] });
      db.workspaces[wsId].storeRevision += 1;
      g.promotedMemoryId = mid; g.state = 'completed'; g.statusLabel = '已完成并沉淀至长期记忆';
      return jsonRes({ workspaceId: wsId, state: snapshotBootstrap() });
    }
    const trgMatch = path.match(/^\/api\/routines\/([^/]+)\/trigger$/);
    if (trgMatch && method === 'POST') {
      const r = db.routines.find((x) => x.id === trgMatch[1]);
      if (r) r.lastRun = `刚刚 (${nowHm()}) · 只读快照汇总执行成功`;
      return jsonRes(snapshotBootstrap());
    }
    const tglMatch = path.match(/^\/api\/routines\/([^/]+)\/toggle$/);
    if (tglMatch && method === 'POST') {
      const r = db.routines.find((x) => x.id === tglMatch[1]);
      if (r) r.status = r.status === 'active' ? 'paused' : 'active';
      return jsonRes(snapshotBootstrap());
    }

    return errRes(404, 'not_found', `未找到模拟接口: ${method} ${path}`);
  };
})();
