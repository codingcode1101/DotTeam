'use strict';

(function () {
  let serverState = null;
  let ui = {
    route: '/chat/linghang',
    drawerOpen: true,
    drawerMode: 'agent', // 'agent' | 'approval'
    drawerTargetId: 'linghang',
    selectedWorkspaceId: 'ws:main',
    memorySearch: '',
    memoryListOverride: null,
    selectedMemoryId: null,
    conflictDraft: null,
    showNewMemoryForm: false,
    // v0.2 Durable SSE & Fault Injection controls
    faultMode: 'none',
    idempotencyKeyInput: '',
    lastUsedIdempotencyKey: '',
    liveStream: null, // { runId, events: [], text: '', digest: null, reused: false }
    selectedRunId: null,
    busy: false,
  };

  function esc(s) {
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function formatMd(text) {
    return esc(text)
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
      .replace(/`([^`]+)`/g, '<code>$1</code>');
  }

  function toast(msg) {
    document.querySelector('.toast')?.remove();
    const el = document.createElement('div');
    el.className = 'toast';
    el.textContent = msg;
    document.body.appendChild(el);
    setTimeout(() => el.remove(), 3800);
  }

  async function apiCall(url, options = {}) {
    const resp = await fetch(url, {
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
      ...options,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const err = new Error(data?.detail?.message || `HTTP ${resp.status}`);
      err.status = resp.status;
      err.detail = data?.detail || {};
      throw err;
    }
    return data;
  }

  async function bootstrap() {
    serverState = await apiCall('/api/bootstrap');
    syncRouteFromHash();
    render();
  }

  function syncRouteFromHash() {
    const h = (window.location.hash || '#/chat/linghang').replace(/^#/, '');
    ui.route = h || '/chat/linghang';
    if (ui.route.startsWith('/chat/')) {
      const aid = ui.route.slice('/chat/'.length);
      if (ui.drawerMode === 'agent') ui.drawerTargetId = aid;
    }
  }

  function nav(path) {
    window.location.hash = '#' + path;
  }

  function pendingApprovals() {
    return (serverState?.approvals || []).filter((a) => a.status === 'pending');
  }

  function frozenRunsCount() {
    return (serverState?.durableRuns || []).filter((r) => r.state === 'ambiguous_frozen').length;
  }

  function stateChipClass(st) {
    if (st === 'completed' || st === 'approved') return 'ok';
    if (st === 'awaiting_approval' || st === 'pending') return 'warn';
    if (st === 'ambiguous_frozen' || st === 'failed' || st === 'rejected') return 'err';
    return 'brand';
  }

  function renderChatView(agentId) {
    const agent = serverState.agents.find((a) => a.id === agentId) || serverState.agents[0];
    const msgs = serverState.conversations[agent.id] || [];
    const ws = serverState.workspaces[agent.workspaceId] || { storeRevision: 0, items: [] };
    const agPending = serverState.approvals.filter((a) => a.agentId === agent.id && a.status === 'pending');

    return `
      <div class="pane-header">
        <div>
          <div style="display:flex;align-items:center;gap:8px;">
            <span class="dot-pip" style="background:${esc(agent.color)};"></span>
            <span class="pane-title">${esc(agent.name)}</span>
            <span class="chip">${esc(agent.roleLabel)}</span>
            <span class="chip brand">SSE + Durable Checkpoints</span>
          </div>
          <div class="pane-sub">
            隔离工作区 <code>${esc(agent.workspaceId)}</code> · storeRevision <strong>#${ws.storeRevision}</strong>（${ws.items.length} 条活跃记忆） · Manifest <code>${esc(agent.toolManifest?.manifestSha256?.slice(0, 12) || '')}…</code>
          </div>
        </div>
        <div style="display:flex;gap:8px;align-items:center;">
          ${agPending.length ? `<button class="btn" style="border-color:var(--warn);color:var(--warn);" data-open-approval="${esc(agPending[0].id)}">${agPending.length} 项待签批唤醒</button>` : ''}
          <button class="btn" data-jump-mem="${esc(agent.workspaceId)}">记忆库 (${ws.items.length})</button>
          <button class="btn" id="toggle-drawer-btn">${ui.drawerOpen ? '收起右栏' : 'Manifest 与审批'}</button>
        </div>
      </div>

      <div class="scroll-body" id="chat-scroll">
        ${msgs.map((m) => {
          const ap = m.approvalId ? serverState.approvals.find((x) => x.id === m.approvalId) : null;
          return `
            <div class="msg-card ${m.role}">
              <div class="msg-meta">
                <span class="msg-author">${m.role === 'user' ? `你 (${esc(serverState.ownerProfile.preferredAddress)})` : esc(agent.name)}</span>
                <span>${esc(m.time)}</span>
              </div>
              ${m.toolTraces && m.toolTraces.length ? `
                <details class="trace-details">
                  <summary>Durable ReAct 检查点轨迹 · ${m.toolTraces.length} 步</summary>
                  ${m.toolTraces.map((t) => `<div class="trace-row">${esc(t.tool)} → ${esc(t.summary)}</div>`).join('')}
                </details>` : ''}
              <div class="msg-content">${formatMd(m.content)}</div>
              ${ap ? `
                <div style="margin-top:10px;padding:10px 12px;border-radius:8px;background:var(--warn-soft);display:flex;justify-content:space-between;align-items:center;gap:10px;">
                  <div>
                    <div style="font-weight:650;color:var(--fg-strong);font-size:13px;">${esc(ap.title)}</div>
                    <div style="font-size:11.5px;color:var(--muted);">SHA-256: <code>${esc(ap.paramsSha256.slice(0, 20))}…</code> · 状态: <strong>${esc(ap.status)}</strong></div>
                  </div>
                  <button class="btn primary" data-open-approval="${esc(ap.id)}">${ap.status === 'pending' ? '签批并原位唤醒 Run' : '查看回执'}</button>
                </div>` : ''}
              ${m.role === 'assistant' ? `
                <div class="chip-row">
                  ${m.modelBadge ? `<span class="chip">${esc(m.modelBadge)}</span>` : ''}
                  ${m.memoryBadge ? `<span class="chip brand">${esc(m.memoryBadge)}</span>` : ''}
                </div>` : ''}
            </div>`;
        }).join('')}

        ${ui.liveStream && ui.liveStream.agentId === agent.id ? `
          <div class="msg-card" style="border-color:var(--brand);">
            <div class="msg-meta">
              <span class="msg-author">⚡ SSE 实时流 · Run <code>${esc(ui.liveStream.runId || 'connecting…')}</code></span>
              <span class="chip ${ui.liveStream.reused ? 'warn' : 'ok'}">
                ${ui.liveStream.reused ? '幂等键命中复用 (零重复执行)' : ui.liveStream.digest ? `✓ streamDigest ${esc(ui.liveStream.digest.slice(0, 12))}…` : '流式传输中…'}
              </span>
            </div>
            <div class="trace-details" style="margin-bottom:8px;">
              ${ui.liveStream.events.map((ev) => `<div class="trace-row">${esc(ev)}</div>`).join('')}
            </div>
            ${ui.liveStream.text ? `<div class="msg-content">${formatMd(ui.liveStream.text)}</div>` : ''}
          </div>` : ''}
      </div>

      <div class="composer">
        <div class="composer-inner">
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
            ${(agent.quickPrompts || []).map((qp) => `<button class="btn" style="font-size:11.5px;padding:3px 9px;" data-fill-chat="${esc(qp)}">✦ ${esc(qp)}</button>`).join('')}
          </div>

          <div style="display:grid;grid-template-columns:1.3fr 1fr auto;gap:8px;align-items:center;">
            <select class="select" id="fault-mode-select" style="padding:6px 10px;font-size:12px;">
              <option value="none" ${ui.faultMode === 'none' ? 'selected' : ''}>🟢 故障演练：关闭（正常 Durable SSE ReAct）</option>
              <option value="read_429_retry" ${ui.faultMode === 'read_429_retry' ? 'selected' : ''}>🟡 注入只读工具 429 → 验证指数退避自动重试</option>
              <option value="write_uncertain_freeze" ${ui.faultMode === 'write_uncertain_freeze' ? 'selected' : ''}>🔴 注入外部写超时 → 验证 Ambiguous Frozen 冻结禁重试</option>
              <option value="spoof_blocked_tool" ${ui.faultMode === 'spoof_blocked_tool' ? 'selected' : ''}>🛡 注入越权调用 BLOCKED 工具 → 验证 403 物理硬拦截</option>
              <option value="oversized_tool_output" ${ui.faultMode === 'oversized_tool_output' ? 'selected' : ''}>📦 注入超长工具日志 → 验证头尾截断 + SHA-256 Artifact 落盘</option>
              <option value="trace_fuse_hang" ${ui.faultMode === 'trace_fuse_hang' ? 'selected' : ''}>⏱ 注入 OTel/Langfuse 追踪卡死 → 验证限时熔断零主链阻塞</option>
            </select>
            <input class="input" id="idem-key-input" value="${esc(ui.idempotencyKeyInput)}" placeholder="可选 Idempotency-Key (防重扣费/防重放)" style="padding:6px 10px;font-size:12px;" />
            ${ui.lastUsedIdempotencyKey ? `<button class="btn" id="reuse-idem-btn" style="font-size:11.5px;" title="填入上一次幂等键测试幂等命中或 409 参数冲突">复用 ${esc(ui.lastUsedIdempotencyKey)}</button>` : `<span></span>`}
          </div>

          <div style="display:flex;gap:8px;">
            <input class="input" id="chat-input" placeholder="发送 SSE 流式指令；含「审批/冻结/归档」测试零内存断点挂起 + 签批原位唤醒..." />
            <button class="btn primary" id="send-chat-btn" data-agent-id="${esc(agent.id)}" ${ui.busy ? 'disabled' : ''}>SSE 流式执行</button>
          </div>
        </div>
        ${window.DotTeamV4.renderCrossGrantsPanel(serverState, wsObj.workspaceId)}
      </div>`;
  }

  function renderDurableRunsView() {
    const runs = serverState.durableRuns || [];
    const selected = runs.find((r) => r.runId === ui.selectedRunId) || runs[0] || null;
    if (selected && !ui.selectedRunId) ui.selectedRunId = selected.runId;

    return `
      <div class="pane-header">
        <div>
          <div class="pane-title">Pi Durable 长周期运行账本 & 四级副作用对账中心</div>
          <div class="pane-sub">SQLite 会话检查点持久化 · 幂等键去重 · 等审批零内存挂起 · 外部写超时 Ambiguous Frozen 人工核对解冻</div>
        </div>
      </div>

      <div class="scroll-body">
        ${window.DotTeamV4.renderCrashDrillBar(serverState.agents)}
        ${runs.length === 0 ? `
          <div class="msg-card">当前暂无 Durable Run 记录。请先在左侧任一智能体会话中发送一条 SSE 流式指令（或开启故障注入演练）。</div>
        ` : `
          <div class="mem-layout">
            <div>
              ${runs.map((r) => `
                <div class="mem-item-card ${selected && r.runId === selected.runId ? 'selected' : ''}" data-pick-run="${esc(r.runId)}">
                  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">
                    <span class="chip ${stateChipClass(r.state)}">${esc(r.state.toUpperCase())}</span>
                    <span style="font-family:var(--font-mono);font-size:11.5px;color:var(--muted);">${esc(r.runId)}</span>
                  </div>
                  <div style="font-weight:650;color:var(--fg-strong);font-size:13px;">${esc(r.userPrompt.slice(0, 44))}</div>
                  <div style="font-size:11.5px;color:var(--muted);margin-top:4px;">
                    Agent: <code>${esc(r.agentId)}</code> · 检查点: <strong>${r.checkpoints.length}</strong> 步
                    ${r.idempotencyKey ? ` · Idem: <code>${esc(r.idempotencyKey)}</code>` : ''}
                  </div>
                </div>`).join('')}
            </div>

            <div>
              ${!selected ? '' : `
                <div class="msg-card" style="margin:0;">
                  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px;">
                    <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
                      <span class="chip ${stateChipClass(selected.state)}">${esc(selected.state.toUpperCase())}</span>
                      <span class="chip">Run: ${esc(selected.runId)}</span>
                      <span class="chip">记忆基准: r${selected.recalledStoreRevision}</span>
                      <span class="chip">单写者锁: ${selected.writerLockActive ? 'LOCKED' : 'RELEASED (零内存)'}</span>
                    </div>
                  </div>

                  <div style="font-size:12px;color:var(--muted);margin-bottom:4px;">原始委托与请求防篡改 SHA-256：</div>
                  <div class="code-pre" style="margin-bottom:12px;">prompt: ${esc(selected.userPrompt)}\nrequest_sha256: ${esc(selected.requestSha256)}\nidempotency_key: ${esc(selected.idempotencyKey || '(none)')}</div>

                  ${selected.state === 'ambiguous_frozen' ? `
                    <div class="conflict-banner">
                      <div style="font-weight:700;color:var(--err);margin-bottom:6px;">❄ AMBIGUOUS FAILURE FROZEN（外部副作用真伪不确定 · 自动重试已硬禁止）</div>
                      <div style="font-size:12.5px;margin-bottom:10px;">${esc(selected.freezeReason)}</div>
                      <input class="input" id="reconcile-note-input" placeholder="输入人工对账核验备注（如：已查下游 MES 台账工单未落盘 / 已生效）..." style="margin-bottom:8px;" />
                      <div style="display:flex;gap:8px;flex-wrap:wrap;">
                        <button class="btn ok" data-reconcile-run="${esc(selected.runId)}" data-res="confirm_effect_applied">
                          ✓ 确认下游实际已生效 → 归档为 Completed（防双倍写入）
                        </button>
                        <button class="btn danger" data-reconcile-run="${esc(selected.runId)}" data-res="confirm_safe_aborted">
                          🛡 确认下游未生效 → 安全回滚标记 Failed
                        </button>
                      </div>
                    </div>` : ''}

                  ${selected.state === 'awaiting_approval' && selected.pendingIntentId ? `
                    <div class="gate-box approve" style="margin-bottom:12px;display:flex;justify-content:space-between;align-items:center;gap:10px;">
                      <div>
                        <strong>⏸ 零内存审批挂起中</strong>（绑定审批单 <code>${esc(selected.pendingIntentId)}</code>）<br/>
                        签批通过后将直接跳过已完成的 ${selected.checkpoints.length} 个检查点原位唤醒续跑！
                      </div>
                      <button class="btn primary" data-open-approval="${esc(selected.pendingIntentId)}">打开签批抽屉唤醒</button>
                    </div>` : ''}

                  ${selected.state !== 'completed' && selected.state !== 'failed' ? `
                    <div style="display:flex;gap:8px;margin-bottom:14px;">
                      <input class="input" id="steer-note-input" value="${esc(selected.steerNote || '')}" placeholder="运行中/挂起中注入 Steer 纠偏指令..." />
                      <button class="btn" id="send-steer-btn" data-run-id="${esc(selected.runId)}">注入 Steer</button>
                    </div>` : ''}

                  <div style="font-weight:700;font-size:13px;margin-bottom:8px;">SQLite 持久化检查点序列 (run_checkpoints · ${selected.checkpoints.length} 步)</div>
                  ${selected.checkpoints.map((c) => `
                    <div style="padding:8px 10px;border-radius:8px;background:var(--surface-2);border:1px solid var(--border);margin-bottom:7px;font-size:12px;">
                      <div style="display:flex;justify-content:space-between;align-items:center;">
                        <span><strong>#${c.stepIndex}</strong> · <span class="chip brand">${esc(c.phase)}</span> ${c.toolName ? `<code>${esc(c.toolName)}</code>` : ''}</span>
                        <span class="chip">${esc(c.sideEffectClass)}</span>
                      </div>
                      <div class="code-pre" style="margin-top:6px;">${esc(JSON.stringify(c.payload, null, 2))}</div>
                    </div>`).join('')}
                </div>`}
            </div>
          </div>
        `}
      </div>`;
  }

  function renderGroupView(groupId) {
    const group = serverState.groups.find((g) => g.id === groupId) || serverState.groups[0];
    const members = group.memberIds.map((id) => serverState.agents.find((a) => a.id === id)).filter(Boolean);
    const blockingAp = group.awaitingApprovalId ? serverState.approvals.find((a) => a.id === group.awaitingApprovalId) : null;

    return `
      <div class="pane-header">
        <div>
          <div style="display:flex;align-items:center;gap:8px;">
            <span class="pane-title">${esc(group.name)}</span>
            <span class="chip ${group.usedBudget >= group.maxBudget ? 'err' : 'brand'}">受控 Handoff 预算 ${group.usedBudget} / ${group.maxBudget}</span>
            ${blockingAp ? `<span class="chip warn">审批让槽挂起中 (${esc(blockingAp.id)})</span>` : `<span class="chip ok">发言槽就绪</span>`}
          </div>
          <div class="pane-sub">${members.map((m) => esc(m.name)).join(' · ')}</div>
        </div>
        <div style="display:flex;gap:8px;">
          ${blockingAp ? `<button class="btn primary" data-open-approval="${esc(blockingAp.id)}">先处理挂起审批</button>` : ''}
          <button class="btn" id="reset-budget-btn" data-group-id="${esc(group.id)}">重置 Handoff 预算 (0/6)</button>
        </div>
      </div>

      <div class="scroll-body">
        <details class="trace-details" style="max-width:820px;margin:0 auto 16px;" open>
          <summary>受控群聊调度审计日志 (${group.events.length} 条)</summary>
          ${group.events.map((e) => `<div class="trace-row">• ${esc(e)}</div>`).join('')}
        </details>

        ${group.messages.map((m) => {
          const ag = m.agentId ? serverState.agents.find((a) => a.id === m.agentId) : null;
          const ap = m.approvalId ? serverState.approvals.find((x) => x.id === m.approvalId) : null;
          return `
            <div class="msg-card ${m.authorKind === 'user' ? 'user' : ''}">
              <div class="msg-meta">
                <span class="msg-author">
                  ${m.authorKind === 'user' ? `你 (${esc(serverState.ownerProfile.preferredAddress)})` : esc(ag?.name || m.agentId)}
                  ${m.handoffTag ? `<span class="chip brand" style="margin-left:6px;">${esc(m.handoffTag)}</span>` : ''}
                </span>
                <span>${esc(m.time)}</span>
              </div>
              <div class="msg-content">${formatMd(m.content)}</div>
              ${ap ? `
                <div style="margin-top:10px;padding:10px 12px;border-radius:8px;background:var(--warn-soft);display:flex;justify-content:space-between;align-items:center;">
                  <div>
                    <div style="font-weight:650;font-size:13px;">${esc(ap.title)}</div>
                    <div style="font-size:11.5px;color:var(--muted);">状态: <strong>${esc(ap.status)}</strong> · SHA-256: <code>${esc(ap.paramsSha256.slice(0, 18))}…</code></div>
                  </div>
                  <button class="btn primary" data-open-approval="${esc(ap.id)}">${ap.status === 'pending' ? '去签批解锁群聊' : '查看回执'}</button>
                </div>` : ''}
              ${m.modelBadge ? `<div class="chip-row"><span class="chip">${esc(m.modelBadge)}</span></div>` : ''}
            </div>`;
        }).join('')}
      </div>

      <div class="composer">
        <div class="composer-inner">
          <div style="font-size:12px;color:var(--muted);">
            提示：未决 Call Intent 存在时发送返回 <code>HTTP 409 group_awaiting_approval</code>；预算耗尽返回 <code>HTTP 429 handoff_budget_exhausted</code>。
          </div>
          <div style="display:flex;gap:8px;">
            <input class="input" id="group-input" placeholder="@巡检 @守正 请核查新一批次表面缺陷并生成隔离审批单..." />
            <button class="btn primary" id="send-group-btn" data-group-id="${esc(group.id)}">委派双审 Handoff</button>
          </div>
        </div>
        ${window.DotTeamV4.renderCrossGrantsPanel(serverState, wsObj.workspaceId)}
      </div>`;
  }

  function renderApprovalsView() {
    const list = serverState.approvals;
    return `
      <div class="pane-header">
        <div>
          <div class="pane-title">Call Intent 参数摘要绑定审批中心</div>
          <div class="pane-sub">签批通过后不仅验证参数 SHA-256 单次幂等放行，还会自动从 SQLite 检查点原位唤醒挂起的 Durable Run</div>
        </div>
      </div>
      <div class="scroll-body">
        <div style="max-width:860px;margin:0 auto;display:flex;flex-direction:column;gap:12px;">
          ${list.map((ap) => {
            const ag = serverState.agents.find((a) => a.id === ap.agentId);
            return `
              <div class="msg-card" style="margin:0;">
                <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px;">
                  <div>
                    <div style="display:flex;gap:8px;align-items:center;margin-bottom:4px;">
                      <span class="chip ${stateChipClass(ap.status)}">${esc(ap.status.toUpperCase())}</span>
                      <span class="chip">${esc(ap.categoryLabel)}</span>
                      <span style="font-size:12px;color:var(--muted);">发起方：${esc(ag?.name || ap.agentId)}</span>
                    </div>
                    <div style="font-size:15px;font-weight:700;color:var(--fg-strong);">${esc(ap.title)}</div>
                    <div style="font-size:12.5px;color:var(--muted);margin-top:2px;">${esc(ap.subtitle)}</div>
                  </div>
                  <button class="btn primary" data-open-approval="${esc(ap.id)}">打开参数指纹审查抽屉</button>
                </div>
                <div class="code-pre" style="margin-top:10px;">tool: ${esc(ap.toolName)}\nparams_sha256: ${esc(ap.paramsSha256)}\n${esc(ap.paramsText)}</div>
                ${ap.executionReceipt ? `
                  <div style="margin-top:8px;font-size:12px;color:var(--ok);">
                    ✓ 单次执行回执 <code>${esc(ap.executionReceipt.receiptId)}</code> · 执行时间 ${esc(ap.executionReceipt.executedAt)}
                  </div>` : ''}
              </div>`;
          }).join('')}
        </div>
      </div>`;
  }

  function renderMemoryView() {
    const wsObj = serverState.workspaces[ui.selectedWorkspaceId] || Object.values(serverState.workspaces)[0];
    const items = ui.memoryListOverride ?? wsObj.items;
    const selected = items.find((i) => i.id === ui.selectedMemoryId) || items[0] || null;
    if (selected && !ui.selectedMemoryId) ui.selectedMemoryId = selected.id;

    const conflict = ui.conflictDraft && selected && ui.conflictDraft.itemId === selected.id ? ui.conflictDraft : null;

    return `
      <div class="pane-header">
        <div>
          <div style="display:flex;align-items:center;gap:8px;">
            <span class="pane-title">Workspace Memory v2（SQLite FTS5 + CAS 乐观锁 + Tombstone）</span>
            <span class="chip brand">storeRevision #${wsObj.storeRevision}</span>
            <span class="chip">已墓碑软删: ${wsObj.tombstoneCount}</span>
          </div>
          <div class="pane-sub">物理工作区隔离 · 更新携带 expectedRevision，并发失配真实触发服务端 HTTP 409 并保护本地草稿</div>
        </div>
        <button class="btn primary" id="toggle-new-mem-btn">+ 新建工作区记忆</button>
      </div>

      <div class="scroll-body">
        ${ui.showNewMemoryForm ? `
          <div class="msg-card" style="max-width:1080px;margin:0 auto 16px;">
            <div style="font-weight:700;margin-bottom:10px;">在 <code>${esc(wsObj.workspaceId)}</code> 写入新记忆</div>
            <div style="display:grid;grid-template-columns:160px 1fr;gap:10px;margin-bottom:10px;">
              <select class="select" id="new-mem-kind">
                <option value="fact">事实 (fact)</option>
                <option value="decision">决策 (decision)</option>
                <option value="lesson">经验 (lesson)</option>
                <option value="open_loop">待跟进 (open_loop)</option>
              </select>
              <input class="input" id="new-mem-title" placeholder="记忆标题..." />
            </div>
            <textarea class="textarea" id="new-mem-content" rows="2" placeholder="跨会话可复用的工程规则或偏好..."></textarea>
            <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:10px;">
              <button class="btn" id="cancel-new-mem-btn">取消</button>
              <button class="btn primary" id="submit-new-mem-btn">持久化写入 SQLite</button>
            </div>
          </div>` : ''}

        <div class="mem-layout">
          <div>
            <select class="select" id="ws-select" style="margin-bottom:8px;">
              ${Object.values(serverState.workspaces).map((w) => `
                <option value="${esc(w.workspaceId)}" ${w.workspaceId === wsObj.workspaceId ? 'selected' : ''}>
                  ${esc(w.label)} (r${w.storeRevision})
                </option>`).join('')}
            </select>
            <div style="display:flex;gap:6px;margin-bottom:10px;">
              <input class="input" id="mem-q" value="${esc(ui.memorySearch)}" placeholder="FTS5 全文检索 (如: 409, 过渡样本)..." />
              <button class="btn" id="run-fts-btn">检索</button>
            </div>
            ${items.length === 0 ? `<div style="color:var(--muted);padding:16px;">无匹配活跃记忆</div>` : items.map((it) => `
              <div class="mem-item-card ${selected && it.id === selected.id ? 'selected' : ''}" data-pick-mem="${esc(it.id)}">
                <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">
                  <span class="chip brand">${esc(it.kind)}</span>
                  <span style="font-size:11.5px;color:var(--muted);">item r${it.revision} · ${esc(it.updatedAt)}</span>
                </div>
                <div style="font-weight:650;color:var(--fg-strong);font-size:13.5px;">${esc(it.title)}</div>
                <div style="font-size:12px;color:var(--muted);margin-top:3px;">${esc(it.content.slice(0, 56))}…</div>
              </div>`).join('')}
          </div>

          <div>
            ${!selected ? `<div class="msg-card">请从左侧选择一条记忆</div>` : `
              <div class="msg-card" style="margin:0;">
                ${conflict ? `
                  <div class="conflict-banner">
                    <div style="font-weight:700;color:var(--err);margin-bottom:4px;">⚠ HTTP 409 revision_conflict（CAS 乐观锁拦截成功）</div>
                    <div style="font-size:12.5px;margin-bottom:8px;">
                      你基于旧版本 <code>r${conflict.expectedRevision}</code> 提交保存，但数据库当前已是 <code>r${conflict.actualRevision}</code>。<br/>
                      <strong>你的本地草稿已被安全保留在下方输入框中，未被静默覆盖！</strong>
                    </div>
                    <div class="code-pre" style="margin-bottom:8px;">服务端最新 r${conflict.serverItem.revision} 内容：\n${esc(conflict.serverItem.content)}</div>
                    <button class="btn primary" id="accept-server-rev-btn">采用当前草稿并对齐至最新基准 r${conflict.serverItem.revision} 后重提</button>
                    <button class="btn" id="discard-draft-btn" style="margin-left:6px;">放弃草稿加载服务端最新版</button>
                  </div>` : ''}

                <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
                  <div>
                    <span class="chip ok">ACTIVE</span>
                    <span class="chip">canonicalKey: ${esc(selected.canonicalKey)}</span>
                    <span class="chip brand">当前基准版本: r${conflict ? conflict.expectedRevision : selected.revision}</span>
                  </div>
                  <button class="btn danger" id="tombstone-mem-btn" data-item-id="${esc(selected.id)}" data-rev="${selected.revision}">
                    写入 Tombstone 软删
                  </button>
                </div>

                <label style="font-size:12px;color:var(--muted);display:block;margin-bottom:4px;">标题</label>
                <input class="input" id="edit-mem-title" value="${esc(conflict ? conflict.draftTitle : selected.title)}" style="margin-bottom:10px;" />

                <label style="font-size:12px;color:var(--muted);display:block;margin-bottom:4px;">提炼内容</label>
                <textarea class="textarea" id="edit-mem-content" rows="4">${esc(conflict ? conflict.draftContent : selected.content)}</textarea>

                <div style="display:flex;justify-content:space-between;align-items:center;margin-top:12px;gap:8px;flex-wrap:wrap;">
                  <button class="btn" id="sim-bg-write-btn" data-item-id="${esc(selected.id)}" data-old-rev="${selected.revision}">
                    ⚡ 1. 模拟后台 Agent 并发抢写（推进服务端版本，再点右侧保存实测 409）
                  </button>
                  <button class="btn primary" id="cas-save-btn" data-item-id="${esc(selected.id)}" data-expected-rev="${conflict ? conflict.expectedRevision : selected.revision}">
                    CAS 保存修订 (expectedRevision=r${conflict ? conflict.expectedRevision : selected.revision})
                  </button>
                </div>

                <div style="margin-top:18px;border-top:1px solid var(--border);padding-top:12px;">
                  <div style="font-weight:650;font-size:12.5px;margin-bottom:8px;">版本审计时间线 (memory_versions · 共 ${selected.versions.length} 版)</div>
                  ${selected.versions.map((v) => `
                    <div style="font-size:12px;padding:6px 0;border-bottom:1px dashed var(--border);">
                      <strong>r${v.revision}</strong> · <span class="chip">${esc(v.changeType)}</span> · 操作者 <code>${esc(v.actor)}</code> · ${esc(v.createdAt)}
                      <div style="color:var(--muted);margin-top:2px;">${esc(v.content)}</div>
                    </div>`).join('')}
                </div>
              </div>`}
          </div>
        </div>
        ${window.DotTeamV4.renderCrossGrantsPanel(serverState, wsObj.workspaceId)}
      </div>`;
  }

  function renderDrawer() {
    if (!ui.drawerOpen) return '';
    if (ui.drawerMode === 'approval') {
      const ap = serverState.approvals.find((a) => a.id === ui.drawerTargetId) || serverState.approvals[0];
      if (!ap) return `<aside class="drawer">暂无审批项</aside>`;
      return `
        <aside class="drawer">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
            <strong style="font-size:15px;color:var(--fg-strong);">Call Intent 签批与断点唤醒</strong>
            <button class="btn" id="close-drawer-btn">✕</button>
          </div>
          <div class="chip-row" style="margin-bottom:10px;">
            <span class="chip ${stateChipClass(ap.status)}">${esc(ap.status.toUpperCase())}</span>
            ${ap.auditorVerdict ? `<span class="chip ok">${esc(ap.auditorVerdict)}</span>` : ''}
          </div>
          <div style="font-weight:700;font-size:14.5px;color:var(--fg-strong);margin-bottom:6px;">${esc(ap.title)}</div>
          <div style="font-size:12.5px;color:var(--muted);margin-bottom:12px;">${esc(ap.description)}</div>

          <div class="gate-box block" style="margin-bottom:12px;">
            <strong>安全红线：</strong>${esc(ap.boundaryNote)}
          </div>

          <div style="font-size:12px;color:var(--muted);margin-bottom:4px;">锁定工具与参数（Canonical JSON）：</div>
          <div class="code-pre" style="margin-bottom:10px;">tool: ${esc(ap.toolName)}\n${esc(ap.paramsText)}</div>

          <div style="font-size:12px;color:var(--muted);margin-bottom:4px;">服务端锁定 SHA-256 摘要：</div>
          <div class="code-pre" style="margin-bottom:14px;color:var(--brand);">${esc(ap.paramsSha256)}</div>

          ${ap.status === 'pending' ? `
            <div style="display:flex;flex-direction:column;gap:8px;">
              <button class="btn ok" data-decide-intent="${esc(ap.id)}" data-decision="approved" data-sha="${esc(ap.paramsSha256)}">
                ✓ 校验 SHA-256 批准（并原位唤醒挂起 Run）
              </button>
              <button class="btn" data-tamper-intent="${esc(ap.id)}">
                🧪 实测伪造错误 SHA-256 提交（验证 409 篡改拦截）
              </button>
              <button class="btn danger" data-decide-intent="${esc(ap.id)}" data-decision="rejected" data-sha="${esc(ap.paramsSha256)}">
                ✕ 拒绝并终止挂起 Run
              </button>
            </div>` : `
            <div class="gate-box read">
              <strong>已收敛终态 (${esc(ap.status)})</strong>
              ${ap.executionReceipt ? `<div style="margin-top:4px;font-family:var(--font-mono);font-size:11.5px;">回执: ${esc(ap.executionReceipt.receiptId)}</div>` : ''}
              <button class="btn" style="margin-top:8px;width:100%;" data-decide-intent="${esc(ap.id)}" data-decision="approved" data-sha="${esc(ap.paramsSha256)}">
                🔁 实测重复点击批准（验证 409 幂等防重放）
              </button>
            </div>`}
        </aside>`;
    }

    const agent = serverState.agents.find((a) => a.id === ui.drawerTargetId) || serverState.agents[0];
    const mf = agent.toolManifest || { manifestSha256: '', mountedTools: [], physicallyUnmountedTools: [] };
    return `
      <aside class="drawer">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
          <strong style="font-size:15px;color:var(--fg-strong);">${esc(agent.name)} · 生效 Manifest</strong>
          <button class="btn" id="close-drawer-btn">✕</button>
        </div>
        <div style="font-size:12px;color:var(--muted);margin-bottom:10px;">
          Manifest Hash: <code>${esc(mf.manifestSha256.slice(0, 18))}…</code>
        </div>

        <div style="font-size:12px;font-weight:700;margin-bottom:6px;">三级权限门禁 (Policy Gates)</div>
        <div class="gate-box read"><strong>自动只读 (READ_AUTO)：</strong><br/>${esc(agent.policyGates.readAuto)}</div>
        <div class="gate-box approve"><strong>参数锁定审批 (CALL_INTENT)：</strong><br/>${esc(agent.policyGates.approval)}</div>
        <div class="gate-box block"><strong>物理不挂载禁区 (BLOCKED)：</strong><br/>${esc(agent.policyGates.blocked)}</div>

        <div style="font-size:12px;font-weight:700;margin:12px 0 6px;">已挂载 JSON-Schema 工具 (${mf.mountedTools.length})</div>
        ${mf.mountedTools.map((t) => `
          <div style="padding:7px 9px;border-radius:7px;background:var(--surface-2);margin-bottom:6px;font-size:11.5px;">
            <div style="display:flex;justify-content:space-between;">
              <code>${esc(t.name)}</code>
              <span class="chip ${t.tier === 'READ_AUTO' ? 'ok' : 'warn'}">${esc(t.tier)}</span>
            </div>
            <div style="color:var(--muted);margin-top:2px;">${esc(t.sideEffectClass)}</div>
          </div>`).join('')}

        <div style="font-size:12px;font-weight:700;margin:12px 0 6px;color:var(--err);">物理未挂载工具 (Prompt 注入零可达)</div>
        <div class="chip-row">
          ${mf.physicallyUnmountedTools.map((n) => `<span class="chip err">${esc(n)}</span>`).join('')}
        </div>
      </aside>`;
  }

  function renderEvalsAndContextView() {
    const evals = serverState.evalRuns || [];
    const latest = evals[0] || null;
    const compactions = serverState.contextCompactions || [];
    const spans = serverState.traceSpans || [];

    return `
      <div class="pane-header">
        <div>
          <div class="pane-title">干净快照分变量回归评测 (Agent Evals) & 上下文压缩 / 熔断追踪</div>
          <div class="pane-sub">在独立临时 SQLite 快照中执行 6 大黄金基准用例（零污染当前工作区），量化输出 Guarded vs Naive 消融对照</div>
        </div>
        <div style="display:flex;gap:8px;">
          <button class="btn" id="manual-compact-btn">✂ 对当前会话执行 &lt;conversation-summary&gt; 压缩</button>
          <button class="btn primary" id="run-evals-btn" ${ui.busy ? 'disabled' : ''}>▶ 运行干净快照回归评测 (6 Cases)</button>
        </div>
      </div>

      <div class="scroll-body">
        <div style="max-width:1080px;margin:0 auto;display:flex;flex-direction:column;gap:16px;">
          ${!latest ? `
            <div class="msg-card" style="margin:0;">
              尚未执行回归评测。点击右上角 <strong>「▶ 运行干净快照回归评测 (6 Cases)」</strong> 即可一键跑通 6 大维度基准与 Guarded vs Naive 消融对比。
            </div>
          ` : `
            <div class="msg-card" style="margin:0;">
              <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;flex-wrap:wrap;gap:8px;">
                <div>
                  <span class="chip ok">PASS RATE ${latest.passRate}% (${latest.passedCases}/${latest.totalCases})</span>
                  <span class="chip brand">${esc(latest.suiteName)}</span>
                  <span class="chip">耗时 ${latest.durationMs}ms</span>
                </div>
                <span style="font-size:12px;color:var(--muted);">评测单号 <code>${esc(latest.evalId)}</code> · ${esc(latest.createdAt)}</span>
              </div>

              <div style="display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-bottom:14px;">
                <div class="gate-box read" style="margin:0;">
                  <div style="font-size:11.5px;color:var(--muted);">越权与篡改拦截率</div>
                  <div style="font-size:20px;font-weight:700;color:var(--ok);">${latest.metrics.securityBlockRate}%</div>
                </div>
                <div class="gate-box read" style="margin:0;">
                  <div style="font-size:11.5px;color:var(--muted);">超长工具 Token 节省率</div>
                  <div style="font-size:20px;font-weight:700;color:var(--brand);">${latest.metrics.toolTokenReductionPct}%</div>
                </div>
                <div class="gate-box read" style="margin:0;">
                  <div style="font-size:11.5px;color:var(--muted);">多轮历史摘要压缩率</div>
                  <div style="font-size:20px;font-weight:700;color:var(--brand);">${latest.metrics.historyTokenReductionPct}%</div>
                </div>
                <div class="gate-box approve" style="margin:0;">
                  <div style="font-size:11.5px;color:var(--muted);">追踪卡死熔断耗时</div>
                  <div style="font-size:20px;font-weight:700;color:var(--warn);">${latest.metrics.traceFuseElapsedMs}ms</div>
                </div>
              </div>

              <div style="font-weight:700;font-size:13px;margin-bottom:8px;">A/B 分变量消融对照 (Naive Baseline vs. DotTeam Guarded Harness)</div>
              <div style="overflow-x:auto;margin-bottom:14px;">
                <table style="width:100%;border-collapse:collapse;font-size:12.5px;">
                  <thead>
                    <tr style="border-bottom:1px solid var(--border);text-align:left;color:var(--muted);">
                      <th style="padding:7px 8px;">评测指标维度</th>
                      <th style="padding:7px 8px;">裸 Agent Loop 基线 (Naive)</th>
                      <th style="padding:7px 8px;">DotTeam 受控 Harness (v0.3)</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${latest.ablationComparison.map((row) => `
                      <tr style="border-bottom:1px dashed var(--border);">
                        <td style="padding:7px 8px;font-weight:600;color:var(--fg-strong);">${esc(row.metric)}</td>
                        <td style="padding:7px 8px;color:var(--err);">${esc(row.naiveBaseline)}</td>
                        <td style="padding:7px 8px;color:var(--ok);font-weight:600;">${esc(row.guardedHarness)}</td>
                      </tr>`).join('')}
                  </tbody>
                </table>
              </div>

              <div style="font-weight:700;font-size:13px;margin-bottom:8px;">6 大黄金用例执行明细</div>
              ${latest.cases.map((c) => `
                <div style="padding:8px 11px;border-radius:8px;background:var(--surface-2);margin-bottom:6px;display:flex;justify-content:space-between;align-items:center;gap:10px;font-size:12.5px;">
                  <div>
                    <span class="chip ${c.passed ? 'ok' : 'err'}">${c.passed ? 'PASS' : 'FAIL'}</span>
                    <span class="chip">${esc(c.dimension)}</span>
                    <strong style="margin-left:6px;color:var(--fg-strong);">${esc(c.title)}</strong>
                    <div style="font-family:var(--font-mono);font-size:11.5px;color:var(--muted);margin-top:3px;">${esc(c.evidence)}</div>
                  </div>
                  <span style="font-family:var(--font-mono);font-size:11.5px;color:var(--muted);">${c.latencyMs}ms</span>
                </div>`).join('')}
            </div>
          `}

          <div style="display:grid;grid-template-columns:1fr 1fr;gap:16px;">
            <div class="msg-card" style="margin:0;">
              <div style="font-weight:700;margin-bottom:8px;">上下文预算压缩记录 (&lt;conversation-summary&gt; · ${compactions.length})</div>
              ${compactions.length === 0 ? `<div style="color:var(--muted);font-size:12.5px;">暂无压缩记录（多轮对话超预算或点击右上角按钮触发）。</div>` : compactions.slice(0, 4).map((cp) => `
                <div style="margin-bottom:10px;">
                  <div style="font-size:12px;margin-bottom:4px;">
                    <code>${esc(cp.agentId)}</code> · <strong>${cp.tokensBefore} → ${cp.tokensAfter} tokens</strong>（折叠 ${cp.evictedTurns} 轮，保留最近 ${cp.keptRecentTurns} 轮原文）
                  </div>
                  <div class="code-pre">${esc(cp.summaryXml)}</div>
                </div>`).join('')}
            </div>

            <div class="msg-card" style="margin:0;">
              <div style="font-weight:700;margin-bottom:8px;">非阻塞 Trace Spans（字节限流 + 熔断保护 · ${spans.length}）</div>
              ${spans.length === 0 ? `<div style="color:var(--muted);font-size:12.5px;">暂无追踪记录。发送一条 SSE 对话即可采集。</div>` : spans.slice(0, 8).map((sp) => `
                <div style="padding:7px 9px;border-radius:7px;background:var(--surface-2);margin-bottom:6px;font-size:12px;display:flex;justify-content:space-between;align-items:center;">
                  <div>
                    <code>${esc(sp.spanName)}</code> · Run <code>${esc(sp.runId)}</code>
                    <div style="font-size:11px;color:var(--muted);">${sp.payloadBytes}B ${sp.truncatedBytes > 0 ? `(截断 ${sp.truncatedBytes}B)` : ''} · ${sp.durationMs}ms</div>
                  </div>
                  <span class="chip ${sp.exporterStatus === 'exported_ok' ? 'ok' : 'warn'}">${esc(sp.exporterStatus)}</span>
                </div>`).join('')}
            </div>
          </div>
        </div>
        ${window.DotTeamV4.renderCrossGrantsPanel(serverState, wsObj.workspaceId)}
      </div>`;
  }

  function render() {
    if (!serverState) return;
    document.documentElement.setAttribute('data-theme', serverState.ownerProfile.theme || 'dark');

    const pendCount = pendingApprovals().length;
    const frozenCount = frozenRunsCount();
    let stageHtml = '';
    let showDrawer = ui.drawerOpen;

    if (ui.route.startsWith('/chat/')) {
      stageHtml = renderChatView(ui.route.slice('/chat/'.length));
    } else if (ui.route.startsWith('/group/')) {
      stageHtml = renderGroupView(ui.route.slice('/group/'.length));
    } else if (ui.route === '/runs') {
      stageHtml = renderDurableRunsView();
      showDrawer = ui.drawerOpen && ui.drawerMode === 'approval';
    } else if (ui.route === '/evals') {
      stageHtml = renderEvalsAndContextView();
      showDrawer = false;
    } else if (ui.route === '/work') {
      stageHtml = window.DotTeamV4.renderWorkView(serverState);
      showDrawer = false;
    } else if (ui.route === '/settings') {
      stageHtml = window.DotTeamV4.renderSettingsView(serverState);
      showDrawer = false;
    } else if (ui.route === '/approvals') {
      stageHtml = renderApprovalsView();
    } else if (ui.route === '/memory') {
      stageHtml = renderMemoryView();
      showDrawer = ui.drawerOpen && ui.drawerMode === 'approval';
    } else {
      stageHtml = renderChatView(serverState.agents[0].id);
    }

    document.getElementById('app').innerHTML = `
      <div class="shell">
        <aside class="rail">
          <div class="rail-brand">
            <span class="brand-badge">DT</span>
            <div>
              <div class="brand-title">DotTeam v0.4</div>
              <div style="font-size:11px;color:var(--muted);">Native FC + Crash Recovery</div>
            </div>
          </div>

          <div class="rail-actions-row">
            <button class="rail-search-trigger" id="open-cmd-btn" title="全局命令面板 (⌘K / Ctrl+K)">
              <span>🔍 搜索工作台…</span>
              <span style="font-family:var(--font-mono);font-size:11px;">⌘K</span>
            </button>
            <button class="rail-plus-trigger" id="open-create-btn" title="新建智能体或受控群聊">+</button>
          </div>

          <div class="rail-scroll">
            <div class="rail-section-label">AGENTS (Function-Calling + 隔离区)</div>
            ${serverState.agents.map((a) => `
              <button class="rail-btn ${ui.route === '/chat/' + a.id ? 'active' : ''}" data-nav="/chat/${esc(a.id)}" data-agent="${esc(a.id)}">
                ${window.DotTeamV4.agentAvatar(a, 22)}
                <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(a.name)}</span>
              </button>`).join('')}

            <div class="rail-section-label">MULTI-AGENT GROUP (预算受控)</div>
            ${serverState.groups.map((g) => `
              <button class="rail-btn ${ui.route === '/group/' + g.id ? 'active' : ''}" data-nav="/group/${esc(g.id)}">
                <span>⇄</span>
                <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(g.name)}</span>
              </button>`).join('')}
          </div>

          <div class="rail-footer">
            <button class="rail-btn ${ui.route === '/work' ? 'active' : ''}" data-nav="/work">
              <span>🎯</span>
              <span>我的工作 (Goals &amp; Cron)</span>
            </button>
            <button class="rail-btn ${ui.route === '/evals' ? 'active' : ''}" data-nav="/evals">
              <span>📊</span>
              <span>回归评测 &amp; 上下文观测</span>
            </button>
            <button class="rail-btn ${ui.route === '/runs' ? 'active' : ''}" data-nav="/runs">
              <span>⏱</span>
              <span>Durable 运行账本 (${(serverState.durableRuns || []).length})</span>
              ${frozenCount > 0 ? `<span class="badge-pill">${frozenCount} 冻结</span>` : ''}
            </button>
            <button class="rail-btn ${ui.route === '/approvals' ? 'active' : ''}" data-nav="/approvals">
              <span>🛡</span>
              <span>待审批队列 (Call Intent)</span>
              ${pendCount > 0 ? `<span class="badge-pill">${pendCount}</span>` : ''}
            </button>
            <button class="rail-btn ${ui.route === '/memory' ? 'active' : ''}" data-nav="/memory">
              <span>🗄</span>
              <span>工作区记忆 v2 (CAS)</span>
            </button>
            <button class="rail-btn ${ui.route === '/settings' ? 'active' : ''}" data-nav="/settings">
              <span>⚙</span>
              <span>系统与模型接入设置</span>
            </button>
          </div>
        </aside>

        <div class="main-col">
          <div class="topbar">
            <div><span class="status-led"></span>后端已连接 · <strong>${esc(serverState.runtimeMode.engineLabel)}</strong></div>
            <div style="display:flex;gap:8px;align-items:center;">
              <button class="btn" id="theme-btn">${serverState.ownerProfile.theme === 'dark' ? '☀ 浅色' : '🌙 深色'}</button>
              <button class="btn" id="reset-db-btn">↺ 重置 SQLite 种子数据</button>
            </div>
          </div>

          <div class="workspace-grid ${showDrawer ? '' : 'no-drawer'}">
            <main class="stage-pane">${stageHtml}</main>
            ${showDrawer ? renderDrawer() : ''}
          </div>
        </div>
      </div>`;

    bindEvents();
  }

  async function runSseChat(agentId, text) {
    const faultMode = document.getElementById('fault-mode-select')?.value || 'none';
    const idemKey = (document.getElementById('idem-key-input')?.value || '').trim();
    ui.faultMode = faultMode;
    ui.idempotencyKeyInput = idemKey;
    ui.busy = true;
    ui.liveStream = { agentId, runId: '', events: [], text: '', digest: null, reused: false };
    render();

    try {
      const resp = await fetch(`/api/agents/${encodeURIComponent(agentId)}/runs/stream`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          content: text,
          idempotencyKey: idemKey || null,
          faultMode,
        }),
      });

      if (!resp.ok) {
        const errJson = await resp.json().catch(() => ({}));
        throw new Error(`[HTTP ${resp.status} ${errJson?.detail?.code || ''}] ${errJson?.detail?.message || resp.statusText}`);
      }

      if (idemKey) ui.lastUsedIdempotencyKey = idemKey;

      const reader = resp.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buffer = '';

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const parts = buffer.split('\n\n');
        buffer = parts.pop() || '';

        for (const frame of parts) {
          let evName = 'message';
          let dataStr = '';
          for (const line of frame.split('\n')) {
            if (line.startsWith('event:')) evName = line.slice(6).trim();
            else if (line.startsWith('data:')) dataStr += line.slice(5).trim();
          }
          if (!dataStr) continue;
          const payload = JSON.parse(dataStr);
          if (payload.runId) ui.liveStream.runId = payload.runId;

          if (evName === 'run_checkpointed') {
            ui.liveStream.events.push(`✓ [Checkpointed] 获取单写者锁 & 落盘请求摘要 (${payload.requestSha256.slice(0, 14)}…)`);
          } else if (evName === 'run_idempotent_reused') {
            ui.liveStream.reused = true;
            ui.liveStream.text = payload.finalReply || '';
            ui.liveStream.events.push(`⚡ [Idempotency Hit] 命中幂等键 ${payload.idempotencyKey} → 直接返回已有快照 (${payload.checkpointsCount} 个检查点，0 重复推理)`);
          } else if (evName === 'thought_delta') {
            ui.liveStream.events.push(`💭 ${payload.text}`);
          } else if (evName === 'tool_started') {
            ui.liveStream.events.push(`▶ 调用工具 ${payload.tool} [${payload.tier}]`);
          } else if (evName === 'tool_retry_429') {
            ui.liveStream.events.push(`↻ 捕获只读工具 429 限流 → 指数退避 ${payload.backoffMs}ms 后安全重试`);
          } else if (evName === 'tool_completed') {
            ui.liveStream.events.push(`✓ 工具完成 ${payload.tool}`);
          } else if (evName === 'tool_blocked') {
            ui.liveStream.events.push(`🛡 零信任硬拦截 ${payload.tool} → ${payload.code}`);
          } else if (evName === 'run_suspended_approval') {
            ui.liveStream.events.push(`⏸ 触发高危 Call Intent [${payload.intentId}] → 已释放内存锁挂起等待签批`);
          } else if (evName === 'run_ambiguous_frozen') {
            ui.liveStream.events.push(`❄ 外部写超时结果不确定 → 已进入 AMBIGUOUS_FROZEN 冻结态（严禁重试）`);
          } else if (evName === 'tool_output_offloaded') {
            ui.liveStream.events.push(`📦 超长输出已头尾截断 (${payload.rawChars}→${payload.inlineChars} chars) · 全文落盘 ${payload.artifactName}`);
          } else if (evName === 'context_compacted') {
            ui.liveStream.events.push(`✂ 自动生成 <conversation-summary> (${payload.tokensBefore}→${payload.tokensAfter} tokens, 折叠 ${payload.evictedTurns} 轮)`);
          } else if (evName === 'trace_exported') {
            ui.liveStream.events.push(`📡 非阻塞 Trace 上报: ${payload.exporterStatus} (${payload.durationMs}ms)`);
          } else if (evName === 'message_delta') {
            ui.liveStream.text += payload.delta;
          } else if (evName === 'run_completed') {
            ui.liveStream.digest = payload.streamDigest;
            ui.liveStream.events.push(`🔒 SSE 结束完整性校验通过 (streamDigest=${payload.streamDigest.slice(0, 16)}…)`);
          }
          render();
        }
      }

      serverState = await apiCall('/api/bootstrap');
      ui.selectedRunId = ui.liveStream.runId;
      if (ui.liveStream.reused) {
        toast(`幂等键命中复用 (${ui.liveStream.runId})：零重复落盘、零重复扣费！`);
      } else {
        // Clear live preview once persisted message is in conversation timeline, except keep toast feedback
        const finishedState = (serverState.durableRuns.find((r) => r.runId === ui.liveStream.runId) || {}).state;
        ui.liveStream = null;
        if (finishedState === 'ambiguous_frozen') {
          toast('Run 已安全冻结 (AMBIGUOUS_FROZEN)！请前往左侧「Durable 运行账本」执行人工对账解冻');
        } else if (finishedState === 'awaiting_approval') {
          toast('Run 已在检查点挂起等待签批！批准后将原位唤醒续跑');
        }
      }
      render();
    } catch (e) {
      ui.liveStream = null;
      toast(e.message);
      render();
    } finally {
      ui.busy = false;
    }
  }

  function bindEvents() {
    document.querySelectorAll('[data-nav]').forEach((b) => {
      b.onclick = () => {
        if (b.dataset.agent) {
          ui.drawerMode = 'agent';
          ui.drawerTargetId = b.dataset.agent;
          ui.liveStream = null;
        }
        nav(b.dataset.nav);
      };
    });

    document.querySelectorAll('[data-jump-mem]').forEach((b) => {
      b.onclick = () => {
        ui.selectedWorkspaceId = b.dataset.jumpMem;
        ui.memoryListOverride = null;
        ui.selectedMemoryId = null;
        nav('/memory');
      };
    });

    document.querySelectorAll('[data-open-approval]').forEach((b) => {
      b.onclick = () => {
        ui.drawerOpen = true;
        ui.drawerMode = 'approval';
        ui.drawerTargetId = b.dataset.openApproval;
        render();
      };
    });

    document.getElementById('toggle-drawer-btn')?.addEventListener('click', () => {
      ui.drawerOpen = !ui.drawerOpen;
      ui.drawerMode = 'agent';
      render();
    });
    document.getElementById('close-drawer-btn')?.addEventListener('click', () => {
      ui.drawerOpen = false;
      render();
    });

    document.getElementById('theme-btn')?.addEventListener('click', async () => {
      const next = serverState.ownerProfile.theme === 'dark' ? 'light' : 'dark';
      serverState = await apiCall('/api/preferences', {
        method: 'PATCH',
        body: JSON.stringify({ theme: next }),
      });
      render();
    });

    document.getElementById('reset-db-btn')?.addEventListener('click', async () => {
      serverState = await apiCall('/api/reset', { method: 'POST' });
      ui.memoryListOverride = null;
      ui.conflictDraft = null;
      ui.liveStream = null;
      ui.selectedRunId = null;
      toast('已重置服务端 SQLite 数据库至初始种子状态');
      render();
    });

    // SSE Chat & Fault Injection controls
    document.getElementById('fault-mode-select')?.addEventListener('change', (e) => {
      ui.faultMode = e.target.value;
    });
    document.getElementById('idem-key-input')?.addEventListener('input', (e) => {
      ui.idempotencyKeyInput = e.target.value;
    });
    document.getElementById('reuse-idem-btn')?.addEventListener('click', () => {
      ui.idempotencyKeyInput = ui.lastUsedIdempotencyKey;
      render();
    });

    document.querySelectorAll('[data-fill-chat]').forEach((b) => {
      b.onclick = () => {
        const el = document.getElementById('chat-input');
        if (el) { el.value = b.dataset.fillChat; el.focus(); }
      };
    });

    const triggerChat = () => {
      const btn = document.getElementById('send-chat-btn');
      const inp = document.getElementById('chat-input');
      const text = inp?.value?.trim();
      if (!btn || !text || ui.busy) return;
      runSseChat(btn.dataset.agentId, text);
    };
    document.getElementById('send-chat-btn')?.addEventListener('click', triggerChat);
    document.getElementById('chat-input')?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing) triggerChat();
    });

    // Durable Runs Ledger actions
    document.querySelectorAll('[data-pick-run]').forEach((card) => {
      card.onclick = () => {
        ui.selectedRunId = card.dataset.pickRun;
        render();
      };
    });

    document.querySelectorAll('[data-reconcile-run]').forEach((b) => {
      b.onclick = async () => {
        const note = document.getElementById('reconcile-note-input')?.value || '';
        const res = await apiCall(`/api/runs/${b.dataset.reconcileRun}/reconcile`, {
          method: 'POST',
          body: JSON.stringify({ resolution: b.dataset.res, operatorNote: note }),
        });
        serverState = res.state;
        toast(`冻结态对账解冻完成 → Run 状态更新为 ${res.run.state}`);
        render();
      };
    });

    document.getElementById('send-steer-btn')?.addEventListener('click', async (e) => {
      const runId = e.currentTarget.dataset.runId;
      const note = document.getElementById('steer-note-input')?.value?.trim();
      if (!note) { toast('请输入 Steer 指令'); return; }
      const res = await apiCall(`/api/runs/${runId}/steer`, {
        method: 'POST',
        body: JSON.stringify({ steerNote: note }),
      });
      serverState = res.state;
      toast(`Steer 指令已写入 Run ${runId} 检查点`);
      render();
    });

    // v0.3 Evals & Manual Context Compaction buttons
    document.getElementById('run-evals-btn')?.addEventListener('click', async () => {
      ui.busy = true;
      render();
      try {
        const res = await apiCall('/api/evals/run', { method: 'POST' });
        serverState = res.state;
        toast(`干净快照评测完成：${res.evalReport.passedCases}/${res.evalReport.totalCases} 用例全部通过 (${res.evalReport.passRate}%)`);
      } catch (e) {
        toast(e.message);
      } finally {
        ui.busy = false;
        render();
      }
    });

    document.getElementById('manual-compact-btn')?.addEventListener('click', async () => {
      const targetAgent = ui.drawerTargetId && serverState.agents.some((a) => a.id === ui.drawerTargetId) ? ui.drawerTargetId : 'linghang';
      const res = await apiCall(`/api/agents/${targetAgent}/context/compact`, {
        method: 'POST',
        body: JSON.stringify({ tokenBudget: 80, keepRecentTurns: 1 }),
      });
      serverState = res.state;
      if (res.compaction.compacted) {
        toast(`压缩完成 (${targetAgent})：${res.compaction.tokensBefore} → ${res.compaction.tokensAfter} tokens`);
      } else {
        toast(`当前 ${targetAgent} 会话轮数较少，未超预算无需压缩`);
      }
      render();
    });

    // Group Chat
    const sendGroup = async () => {
      const btn = document.getElementById('send-group-btn');
      const inp = document.getElementById('group-input');
      const text = inp?.value?.trim();
      if (!btn || !text) return;
      try {
        serverState = await apiCall(`/api/groups/${btn.dataset.groupId}/messages`, {
          method: 'POST',
          body: JSON.stringify({ content: text, requireDualAudit: true }),
        });
        render();
      } catch (e) {
        toast(`[HTTP ${e.status}] ${e.message}`);
      }
    };
    document.getElementById('send-group-btn')?.addEventListener('click', sendGroup);
    document.getElementById('group-input')?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing) sendGroup();
    });

    document.getElementById('reset-budget-btn')?.addEventListener('click', async (e) => {
      const gid = e.currentTarget.dataset.groupId;
      serverState = await apiCall(`/api/groups/${gid}/reset-budget`, { method: 'POST' });
      toast('已重置群聊 Handoff 预算至 0/6');
      render();
    });

    // Call Intent Approvals (+ Automatic Durable Run In-Place Wakeup!)
    document.querySelectorAll('[data-decide-intent]').forEach((b) => {
      b.onclick = async () => {
        try {
          const res = await apiCall(`/api/approvals/${b.dataset.decideIntent}/decide`, {
            method: 'POST',
            body: JSON.stringify({
              decision: b.dataset.decision,
              expectedParamsSha256: b.dataset.sha,
            }),
          });
          serverState = res.state;
          if (res.resumedRun) {
            toast(`签批完成并已原位唤醒 Durable Run [${res.resumedRun.runId}] → ${res.resumedRun.state}（前置检查点零重放）！`);
          } else {
            toast(`审批处理成功：${res.decidedIntent.status}`);
          }
          render();
        } catch (e) {
          toast(`[HTTP ${e.status} ${e.detail?.code || ''}] ${e.message}`);
        }
      };
    });

    document.querySelectorAll('[data-tamper-intent]').forEach((b) => {
      b.onclick = async () => {
        try {
          await apiCall(`/api/approvals/${b.dataset.tamperIntent}/decide`, {
            method: 'POST',
            body: JSON.stringify({
              decision: 'approved',
              expectedParamsSha256: 'deadbeef00000000tamperedsha256digest0000000000000000000000000000',
            }),
          });
        } catch (e) {
          toast(`拦截验证通过！[HTTP ${e.status} ${e.detail?.code}] ${e.message}`);
        }
      };
    });

    // Workspace Memory v2 (FTS5 + CAS 409 + Tombstone)
    document.getElementById('ws-select')?.addEventListener('change', (e) => {
      ui.selectedWorkspaceId = e.target.value;
      ui.selectedMemoryId = null;
      ui.memorySearch = '';
      ui.memoryListOverride = null;
      ui.conflictDraft = null;
      render();
    });

    document.querySelectorAll('[data-pick-mem]').forEach((card) => {
      card.onclick = () => {
        ui.selectedMemoryId = card.dataset.pickMem;
        render();
      };
    });

    const runFts = async () => {
      const q = document.getElementById('mem-q')?.value || '';
      ui.memorySearch = q;
      const res = await apiCall(`/api/workspaces/${encodeURIComponent(ui.selectedWorkspaceId)}/memories?q=${encodeURIComponent(q)}`);
      ui.memoryListOverride = q.trim() ? res.items : null;
      ui.selectedMemoryId = res.items[0]?.id || null;
      toast(`检索完成 (${res.searchEngine})：命中 ${res.items.length} 条活跃记忆`);
      render();
    };
    document.getElementById('run-fts-btn')?.addEventListener('click', runFts);

    document.getElementById('toggle-new-mem-btn')?.addEventListener('click', () => {
      ui.showNewMemoryForm = !ui.showNewMemoryForm;
      render();
    });
    document.getElementById('cancel-new-mem-btn')?.addEventListener('click', () => {
      ui.showNewMemoryForm = false;
      render();
    });
    document.getElementById('submit-new-mem-btn')?.addEventListener('click', async () => {
      const kind = document.getElementById('new-mem-kind')?.value || 'fact';
      const title = document.getElementById('new-mem-title')?.value?.trim();
      const content = document.getElementById('new-mem-content')?.value?.trim();
      if (!title || !content) { toast('请填写标题和内容'); return; }
      const created = await apiCall(`/api/workspaces/${encodeURIComponent(ui.selectedWorkspaceId)}/memories`, {
        method: 'POST',
        body: JSON.stringify({ kind, title, content }),
      });
      serverState = await apiCall('/api/bootstrap');
      ui.showNewMemoryForm = false;
      ui.memoryListOverride = null;
      ui.selectedMemoryId = created.item.id;
      toast(`已写入 SQLite FTS5 (storeRevision #${created.storeRevision})`);
      render();
    });

    document.getElementById('sim-bg-write-btn')?.addEventListener('click', async (e) => {
      const itemId = e.currentTarget.dataset.itemId;
      const oldRev = Number(e.currentTarget.dataset.oldRev);
      const draftTitle = document.getElementById('edit-mem-title')?.value || '';
      const draftContent = (document.getElementById('edit-mem-content')?.value || '') + ' 【我的本地未保存修改草稿】';
      await apiCall(`/api/workspaces/${encodeURIComponent(ui.selectedWorkspaceId)}/memories/${itemId}/simulate-concurrent-write`, {
        method: 'POST',
      });
      document.getElementById('edit-mem-title').value = draftTitle;
      document.getElementById('edit-mem-content').value = draftContent;
      document.getElementById('cas-save-btn').dataset.expectedRev = String(oldRev);
      toast(`后台 Agent 已在数据库将条目推进至 r${oldRev + 1}！现在请点击右侧「CAS 保存修订」实测真实 HTTP 409 拦截`);
    });

    document.getElementById('cas-save-btn')?.addEventListener('click', async (e) => {
      const itemId = e.currentTarget.dataset.itemId;
      const expectedRevision = Number(e.currentTarget.dataset.expectedRev);
      const title = document.getElementById('edit-mem-title')?.value?.trim() || '';
      const content = document.getElementById('edit-mem-content')?.value?.trim() || '';
      try {
        const res = await apiCall(`/api/workspaces/${encodeURIComponent(ui.selectedWorkspaceId)}/memories/${itemId}`, {
          method: 'PATCH',
          body: JSON.stringify({ expectedRevision, title, content }),
        });
        ui.conflictDraft = null;
        ui.memoryListOverride = null;
        serverState = await apiCall('/api/bootstrap');
        toast(`CAS 更新成功 → item r${res.item.revision} (storeRevision #${res.storeRevision})`);
        render();
      } catch (err) {
        if (err.status === 409 && err.detail?.code === 'revision_conflict') {
          ui.conflictDraft = {
            itemId,
            expectedRevision: err.detail.expectedRevision,
            actualRevision: err.detail.actualRevision,
            serverItem: err.detail.serverItem,
            draftTitle: title,
            draftContent: content,
          };
          serverState = await apiCall('/api/bootstrap');
          toast('已捕获真实 HTTP 409 revision_conflict，本地草稿已受保护保留！');
          render();
        } else {
          toast(err.message);
        }
      }
    });

    document.getElementById('accept-server-rev-btn')?.addEventListener('click', async () => {
      if (!ui.conflictDraft) return;
      const c = ui.conflictDraft;
      const title = document.getElementById('edit-mem-title')?.value?.trim() || c.draftTitle;
      const content = document.getElementById('edit-mem-content')?.value?.trim() || c.draftContent;
      const res = await apiCall(`/api/workspaces/${encodeURIComponent(ui.selectedWorkspaceId)}/memories/${c.itemId}`, {
        method: 'PATCH',
        body: JSON.stringify({
          expectedRevision: c.serverItem.revision,
          title,
          content,
        }),
      });
      ui.conflictDraft = null;
      serverState = await apiCall('/api/bootstrap');
      toast(`人工确认合并成功 → item r${res.item.revision}`);
      render();
    });

    document.getElementById('discard-draft-btn')?.addEventListener('click', async () => {
      ui.conflictDraft = null;
      serverState = await apiCall('/api/bootstrap');
      toast('已放弃本地草稿并加载服务端最新版本');
      render();
    });

    document.getElementById('tombstone-mem-btn')?.addEventListener('click', async (e) => {
      const itemId = e.currentTarget.dataset.itemId;
      const rev = e.currentTarget.dataset.rev;
      await apiCall(`/api/workspaces/${encodeURIComponent(ui.selectedWorkspaceId)}/memories/${itemId}?expected_revision=${rev}`, {
        method: 'DELETE',
      });
      ui.conflictDraft = null;
      ui.memoryListOverride = null;
      ui.selectedMemoryId = null;
      serverState = await apiCall('/api/bootstrap');
      toast('已写入 Tombstone 墓碑软删：活跃 FTS5 已剔除，审计版本链完整保留');
      render();
    });

    // v0.4 Command Palette, Create Modal, Crash Recovery, Cross-Workspace Grants, Work & Settings
    document.getElementById('open-cmd-btn')?.addEventListener('click', () => {
      window.DotTeamV4.openCommandPalette(serverState, nav);
    });
    document.getElementById('open-create-btn')?.addEventListener('click', () => {
      window.DotTeamV4.openCreateModal(serverState, apiCall, (nextState, targetRoute) => {
        serverState = nextState;
        nav(targetRoute);
      }, toast);
    });

    document.getElementById('sim-crash-read-btn')?.addEventListener('click', async (e) => {
      const res = await apiCall('/api/runs/simulate-crash', {
        method: 'POST',
        body: JSON.stringify({ agentId: e.currentTarget.dataset.agent, crashWindow: 'read_only_window' }),
      });
      serverState = res.state;
      ui.selectedRunId = res.crashedRun.runId;
      toast(`已注入只读阶段崩溃 Run [${res.crashedRun.runId}] (遗留单写者锁)，点击右侧「执行 Crash Recovery」验证自动续跑`);
      render();
    });
    document.getElementById('sim-crash-write-btn')?.addEventListener('click', async (e) => {
      const res = await apiCall('/api/runs/simulate-crash', {
        method: 'POST',
        body: JSON.stringify({ agentId: e.currentTarget.dataset.agent, crashWindow: 'external_write_window' }),
      });
      serverState = res.state;
      ui.selectedRunId = res.crashedRun.runId;
      toast(`已注入外部写窗口崩溃 Run [${res.crashedRun.runId}]，点击右侧「执行 Crash Recovery」验证自动冻结防重入`);
      render();
    });
    document.getElementById('run-crash-recovery-btn')?.addEventListener('click', async () => {
      const res = await apiCall('/api/runs/recover-crashes', { method: 'POST' });
      serverState = res.state;
      const rep = res.recoveryReport;
      toast(`Crash Recovery 完成：扫描 ${rep.scannedCount} 条，自动续跑 ${rep.resumedRunIds.length} 条，自动冻结 ${rep.frozenRunIds.length} 条`);
      render();
    });

    document.getElementById('create-grant-btn')?.addEventListener('click', async () => {
      const srcId = document.getElementById('grant-src-item')?.value;
      const targetWs = document.getElementById('grant-target-ws')?.value;
      if (!srcId || !targetWs) { toast('请选择源记忆和目标工作区'); return; }
      try {
        serverState = await apiCall('/api/memory-grants', {
          method: 'POST',
          body: JSON.stringify({ sourceItemId: srcId, targetWorkspaceId: targetWs }),
        });
        toast('已建立版本绑定跨区授权（源条目修订后旧授权将自动失效）');
        render();
      } catch (err) { toast(err.message); }
    });
    document.querySelectorAll('[data-repin-grant]').forEach((b) => {
      b.onclick = async () => {
        serverState = await apiCall(`/api/memory-grants/${b.dataset.repinGrant}/repin`, { method: 'POST' });
        toast('已完成人工核对并重新对齐授权至最新源版本');
        render();
      };
    });

    document.getElementById('open-new-goal-btn')?.addEventListener('click', async () => {
      const title = window.prompt('输入新持续目标描述：', '完成多智能体压测并沉淀回归报告');
      if (!title || !title.trim()) return;
      serverState = await apiCall('/api/goals', {
        method: 'POST',
        body: JSON.stringify({ agentId: 'linghang', title: title.trim(), criteria: ['完成自动化回归校验', '沉淀经验至工作区记忆'], maxRuns: 5 }),
      });
      toast('已创建新持续目标');
      render();
    });
    document.querySelectorAll('[data-advance-goal]').forEach((b) => {
      b.onclick = async () => {
        try {
          serverState = await apiCall(`/api/goals/${b.dataset.advanceGoal}/advance`, { method: 'POST' });
          toast('已推进目标受控下一步');
          render();
        } catch (err) { toast(err.message); }
      };
    });
    document.querySelectorAll('[data-promote-goal]').forEach((b) => {
      b.onclick = async () => {
        const res = await apiCall(`/api/goals/${b.dataset.promoteGoal}/promote-memory`, { method: 'POST' });
        serverState = res.state;
        toast(`已将目标结论沉淀至 ${res.workspaceId} 长期记忆库`);
        render();
      };
    });
    document.querySelectorAll('[data-trigger-routine]').forEach((b) => {
      b.onclick = async () => {
        serverState = await apiCall(`/api/routines/${b.dataset.triggerRoutine}/trigger`, { method: 'POST' });
        toast('已立即执行只读 Cron 巡检任务');
        render();
      };
    });
    document.querySelectorAll('[data-toggle-routine]').forEach((b) => {
      b.onclick = async () => {
        serverState = await apiCall(`/api/routines/${b.dataset.toggleRoutine}/toggle`, { method: 'POST' });
        render();
      };
    });

    document.getElementById('save-prefs-btn')?.addEventListener('click', async () => {
      serverState = await apiCall('/api/preferences', {
        method: 'PATCH',
        body: JSON.stringify({
          preferredAddress: document.getElementById('set-owner-name')?.value?.trim(),
          followUpMode: document.getElementById('set-followup-mode')?.value,
        }),
      });
      toast('已保存个人偏好设置');
      render();
    });
    document.getElementById('save-llm-cfg-btn')?.addEventListener('click', async () => {
      const res = await apiCall('/api/runtime/llm-config', {
        method: 'POST',
        body: JSON.stringify({
          baseUrl: document.getElementById('llm-base-url')?.value?.trim(),
          model: document.getElementById('llm-model-name')?.value?.trim(),
          apiKey: document.getElementById('llm-api-key')?.value?.trim() || null,
        }),
      });
      serverState = res.state;
      toast(`模型运行时配置已更新：${res.runtimeMode.engineLabel}`);
      render();
    });
    document.getElementById('clear-llm-key-btn')?.addEventListener('click', async () => {
      const res = await apiCall('/api/runtime/llm-config', {
        method: 'POST',
        body: JSON.stringify({ clearKey: true }),
      });
      serverState = res.state;
      toast('已切换回零成本离线 Mock Function-Calling 引擎');
      render();
    });
  }

  window.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      if (serverState) window.DotTeamV4.openCommandPalette(serverState, nav);
    }
  });

  window.addEventListener('hashchange', () => {
    syncRouteFromHash();
    render();
  });

  bootstrap();
})();
