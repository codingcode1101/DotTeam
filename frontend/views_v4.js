'use strict';

window.DotTeamV4 = (function () {
  const SHAPES = {
    blob: 'M31 5C46 3 59 17 59 32C59 48 46 60 30 59C14 59 4 46 5 30C6 15 16 5 31 5Z',
    hexagon: 'M17 5H47L61 32L47 59H17L3 32Z',
    square: 'M13 8H51Q57 8 57 14V50Q57 56 51 56H13Q7 56 7 50V14Q7 8 13 8Z',
    clover: 'M32 12C12-8-8 14 12 32C-8 50 14 72 32 52C50 72 72 50 52 32C72 14 50-8 32 12Z',
    star: 'M32 3L41 21L61 24L46 39L50 60L32 50L14 60L18 39L3 24L23 21Z',
    spark: 'M32 3Q38 3 41 20Q61 23 61 32Q61 39 42 43Q38 61 32 61Q25 61 21 43Q3 39 3 32Q3 25 21 21Q25 3 32 3Z',
    cloud: 'M16 18C12 4 33 0 39 13C55 5 66 27 54 36C63 52 43 64 32 53C18 65 1 49 10 37C-1 27 4 17 16 18Z',
  };

  function esc(s) {
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function agentAvatar(agent, size = 24) {
    const path = SHAPES[agent?.shape] || SHAPES.blob;
    const color = agent?.color || '#3b82f6';
    const pip = agent?.pendingCount > 0 ? '<span class="avatar-pip">!</span>' : '';
    return `
      <span class="svg-avatar-wrap" style="width:${size}px;height:${size}px;">
        <svg width="${size}" height="${size}" viewBox="0 0 64 64" fill="none">
          <path d="${path}" fill="${esc(color)}" fill-opacity="0.24" stroke="${esc(color)}" stroke-width="2.4"/>
          <rect x="22" y="25" width="5.5" height="10" rx="2.7" fill="currentColor"/>
          <rect x="36.5" y="25" width="5.5" height="10" rx="2.7" fill="currentColor"/>
        </svg>
        ${pip}
      </span>`;
  }

  function renderCrashDrillBar(agents) {
    return `
      <div class="msg-card" style="max-width:1080px;margin:0 auto 14px;border-color:var(--warn);">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
          <div>
            <strong style="color:var(--fg-strong);">💥 进程强杀崩溃恢复演练 (Crash Recovery Scanner)</strong>
            <div style="font-size:12px;color:var(--muted);">
              模拟 <code>kill -9</code> 遗留未释放单写者锁的 Run，再触发启动期恢复扫描：只读断点自动续跑，外部写断点自动冻结为 <code>AMBIGUOUS_FROZEN</code>！
            </div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button class="btn" id="sim-crash-read-btn" data-agent="${esc(agents[0]?.id || 'linghang')}">1a. 模拟只读阶段崩溃</button>
            <button class="btn danger" id="sim-crash-write-btn" data-agent="xunjian">1b. 模拟外部写窗口崩溃</button>
            <button class="btn primary" id="run-crash-recovery-btn">2. 执行 Crash Recovery 扫描器</button>
          </div>
        </div>
      </div>`;
  }

  function renderCrossGrantsPanel(serverState, selectedWorkspaceId) {
    const grants = serverState.crossGrants || [];
    const wsList = Object.values(serverState.workspaces || {});
    const currentWs = serverState.workspaces?.[selectedWorkspaceId];
    const activeItems = currentWs?.items || [];

    return `
      <div class="msg-card" style="max-width:1080px;margin:16px auto 0;">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px;">
          <div>
            <strong style="color:var(--fg-strong);">🔗 跨工作区版本绑定记忆授权 (Version-Pinned Grants · 防污染)</strong>
            <div style="font-size:12px;color:var(--muted);">
              跨区借用精确锁定源条目 <code>pinnedRevision</code>；源条目一旦经 CAS 修订或 Tombstone 删除，旧授权立刻变为 <code>STALE_INVALIDATED</code> 并停止注入！
            </div>
          </div>
        </div>

        <div style="display:grid;grid-template-columns:1.2fr 1fr auto;gap:8px;margin-bottom:12px;">
          <select class="select" id="grant-src-item">
            ${activeItems.length === 0 ? '<option value="">当前工作区无活跃记忆</option>' : activeItems.map((it) => `
              <option value="${esc(it.id)}">[${esc(selectedWorkspaceId)} · r${it.revision}] ${esc(it.title)}</option>`).join('')}
          </select>
          <select class="select" id="grant-target-ws">
            ${wsList.filter((w) => w.workspaceId !== selectedWorkspaceId).map((w) => `
              <option value="${esc(w.workspaceId)}">授权给 → ${esc(w.label)}</option>`).join('')}
          </select>
          <button class="btn primary" id="create-grant-btn">绑定当前版本授权</button>
        </div>

        ${grants.length === 0 ? '<div style="font-size:12.5px;color:var(--muted);">暂无跨区授权记录。</div>' : grants.map((g) => `
          <div style="padding:9px 11px;border-radius:8px;background:var(--surface-2);border:1px solid var(--border);margin-bottom:6px;display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
            <div style="font-size:12.5px;">
              <span class="chip ${g.grantStatus === 'VALID' ? 'ok' : 'err'}">${esc(g.grantStatus)}</span>
              <strong style="margin-left:6px;color:var(--fg-strong);">${esc(g.sourceTitle)}</strong>
              <span style="color:var(--muted);"> (${esc(g.sourceWorkspaceId)} → ${esc(g.targetWorkspaceId)})</span>
              <div style="font-size:11.5px;color:var(--muted);margin-top:3px;">
                锁定版本 <code>r${g.pinnedRevision}</code> / 源当前版本 <code>r${g.currentRevision}</code> · ${esc(g.statusNote)}
              </div>
            </div>
            ${g.grantStatus !== 'VALID' && g.currentStatus === 'active' ? `
              <button class="btn primary" data-repin-grant="${esc(g.grantId)}">人工核对并重新对齐至 r${g.currentRevision}</button>
            ` : ''}
          </div>`).join('')}
      </div>`;
  }

  function renderWorkView(serverState) {
    const goals = serverState.goals || [];
    const routines = serverState.routines || [];
    const agents = serverState.agents || [];

    return `
      <div class="pane-header">
        <div>
          <div class="pane-title">我的工作：持续目标 (Goals) &amp; Cron 例行调度</div>
          <div class="pane-sub">受控步数预算推进目标，完成后一键将经验沉淀写入隔离工作区长期记忆库</div>
        </div>
        <button class="btn primary" id="open-new-goal-btn">+ 新建持续目标</button>
      </div>

      <div class="scroll-body">
        <div style="max-width:1040px;margin:0 auto;display:grid;grid-template-columns:1.25fr 1fr;gap:16px;">
          <div>
            <div style="font-weight:700;margin-bottom:8px;">持续目标账本 (${goals.length})</div>
            ${goals.map((g) => {
              const ag = agents.find((a) => a.id === g.agentId);
              const pct = Math.min(100, Math.round((g.usedRuns / Math.max(1, g.maxRuns)) * 100));
              return `
                <div class="msg-card" style="margin:0 0 12px;">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px;">
                    <span class="chip ${g.state === 'completed' ? 'ok' : 'brand'}">${esc(g.statusLabel)}</span>
                    <span class="chip">预算 ${g.usedRuns}/${g.maxRuns} (${pct}%)</span>
                  </div>
                  <div style="font-weight:700;font-size:14.5px;color:var(--fg-strong);margin-bottom:6px;">${esc(g.title)}</div>
                  <div style="font-size:12px;color:var(--muted);margin-bottom:8px;">负责智能体：${esc(ag?.name || g.agentId)}</div>
                  <div style="margin-bottom:10px;">
                    ${g.criteria.map((c) => `
                      <div style="font-size:12.5px;margin-bottom:3px;color:${c.done ? 'var(--ok)' : 'var(--fg)'};">
                        ${c.done ? '✓' : '○'} ${esc(c.text)}
                      </div>`).join('')}
                  </div>
                  <div style="display:flex;gap:8px;flex-wrap:wrap;">
                    <button class="btn" data-advance-goal="${esc(g.id)}" ${g.usedRuns >= g.maxRuns ? 'disabled' : ''}>▶ 推进受控下一步</button>
                    <button class="btn primary" data-promote-goal="${esc(g.id)}" ${g.promotedMemoryId ? 'disabled' : ''}>
                      ${g.promotedMemoryId ? `✓ 已沉淀 (${esc(g.promotedMemoryId)})` : '★ 沉淀结论至长期记忆'}
                    </button>
                  </div>
                </div>`;
            }).join('')}
          </div>

          <div>
            <div style="font-weight:700;margin-bottom:8px;">Cron 例行巡检任务 (${routines.length})</div>
            ${routines.map((r) => {
              const ag = agents.find((a) => a.id === r.agentId);
              return `
                <div class="msg-card" style="margin:0 0 12px;">
                  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
                    <span class="chip ${r.status === 'active' ? 'ok' : 'warn'}">${r.status === 'active' ? 'ACTIVE' : 'PAUSED'}</span>
                    <code style="font-size:11.5px;">${esc(r.cronExpr)} (${esc(r.timezone)})</code>
                  </div>
                  <div style="font-weight:700;color:var(--fg-strong);margin-bottom:4px;">${esc(r.title)}</div>
                  <div style="font-size:12px;color:var(--muted);margin-bottom:4px;">执行体：${esc(ag?.name || r.agentId)} · 投递：${esc(r.deliveryChannel)}</div>
                  <div style="font-size:12px;color:var(--brand);margin-bottom:10px;">最近运行：${esc(r.lastRun)}</div>
                  <div style="display:flex;gap:8px;">
                    <button class="btn primary" data-trigger-routine="${esc(r.id)}">⚡ 立即运行</button>
                    <button class="btn" data-toggle-routine="${esc(r.id)}">${r.status === 'active' ? '暂停' : '恢复'}</button>
                  </div>
                </div>`;
            }).join('')}
          </div>
        </div>
      </div>`;
  }

  function renderSettingsView(serverState) {
    const rt = serverState.runtimeMode || {};
    const owner = serverState.ownerProfile || {};
    return `
      <div class="pane-header">
        <div>
          <div class="pane-title">系统设置 &amp; 在线 OpenAI Function-Calling 模型接入</div>
          <div class="pane-sub">API Key 仅驻留内存进程、绝不落盘 SQLite；留空时自动使用零成本确定性 Mock Function-Calling 引擎</div>
        </div>
      </div>
      <div class="scroll-body">
        <div style="max-width:760px;margin:0 auto;display:flex;flex-direction:column;gap:14px;">
          <div class="msg-card" style="margin:0;">
            <div style="font-weight:700;margin-bottom:10px;">1. 个人偏好与运行插话策略</div>
            <div style="display:grid;grid-template-columns:1fr 1fr auto;gap:10px;align-items:end;">
              <div>
                <label style="font-size:12px;color:var(--muted);">主人称呼</label>
                <input class="input" id="set-owner-name" value="${esc(owner.preferredAddress || 'Leo')}" />
              </div>
              <div>
                <label style="font-size:12px;color:var(--muted);">运行中插话模式 (Follow-up Mode)</label>
                <select class="select" id="set-followup-mode">
                  <option value="queue" ${owner.followUpMode === 'queue' ? 'selected' : ''}>Queue（有序排队）</option>
                  <option value="steer" ${owner.followUpMode === 'steer' ? 'selected' : ''}>Steer（安全插话纠偏）</option>
                </select>
              </div>
              <button class="btn primary" id="save-prefs-btn">保存偏好</button>
            </div>
          </div>

          <div class="msg-card" style="margin:0;">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
              <strong style="color:var(--fg-strong);">2. 真实大模型原生 Function Calling 配置（兼容 OpenAI / DeepSeek / 智谱 GLM / Qwen）</strong>
              <span class="chip ${rt.liveLlmConfigured ? 'ok' : 'brand'}">${rt.liveLlmConfigured ? 'LIVE FC 已启用' : 'MOCK FC 离线模式'}</span>
            </div>
            <div style="display:flex;flex-direction:column;gap:10px;">
              <div>
                <label style="font-size:12px;color:var(--muted);">API Base URL（如 https://api.deepseek.com/v1 或 https://open.bigmodel.cn/api/paas/v4）</label>
                <input class="input" id="llm-base-url" value="${esc(rt.baseUrl || 'https://api.openai.com/v1')}" />
              </div>
              <div>
                <label style="font-size:12px;color:var(--muted);">模型名称 (Model ID，如 deepseek-chat / glm-4-plus / gpt-4o-mini)</label>
                <input class="input" id="llm-model-name" value="${esc(rt.model || 'gpt-4o-mini')}" />
              </div>
              <div>
                <label style="font-size:12px;color:var(--muted);">API Key（当前状态：${rt.maskedApiKey ? esc(rt.maskedApiKey) : '未配置，走 Mock Function Calling'}）</label>
                <input class="input" id="llm-api-key" type="password" placeholder="粘贴 sk-... 即可立即切换真实大模型多轮工具调用" />
              </div>
              <div style="display:flex;gap:8px;justify-content:flex-end;">
                <button class="btn danger" id="clear-llm-key-btn">切回离线 Mock FC</button>
                <button class="btn primary" id="save-llm-cfg-btn">应用运行时模型配置</button>
              </div>
            </div>
          </div>
        </div>
      </div>`;
  }

  function openCommandPalette(serverState, onNavigate) {
    document.querySelector('.modal-backdrop')?.remove();
    const entries = [
      ...(serverState.agents || []).map((a) => ({ label: `智能体 · ${a.name}`, sub: `${a.roleLabel} (${a.workspaceId})`, path: `/chat/${a.id}` })),
      ...(serverState.groups || []).map((g) => ({ label: `受控群聊 · ${g.name}`, sub: `预算 ${g.usedBudget}/${g.maxBudget}`, path: `/group/${g.id}` })),
      { label: '我的工作 (Goals & Cron 例行任务)', sub: `${(serverState.goals || []).length} 个持续目标`, path: '/work' },
      { label: '回归评测 & 上下文观测 (#/evals)', sub: '干净快照 6 黄金用例 + 熔断 Trace', path: '/evals' },
      { label: 'Durable 运行账本 & 崩溃恢复 (#/runs)', sub: '检查点 · 强杀恢复 · 冻结对账', path: '/runs' },
      { label: '待审批队列 Call Intent (#/approvals)', sub: 'SHA-256 参数绑定审批', path: '/approvals' },
      { label: '工作区记忆 v2 (#/memory)', sub: 'FTS5 · CAS 409 · 跨区版本授权', path: '/memory' },
      { label: '系统与在线模型设置 (#/settings)', sub: '接入 OpenAI / DeepSeek / GLM', path: '/settings' },
    ];

    const wrap = document.createElement('div');
    wrap.className = 'modal-backdrop';
    wrap.innerHTML = `
      <div class="modal-card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
          <strong style="color:var(--fg-strong);">全局命令搜索面板 (⌘K / Ctrl+K)</strong>
          <button class="btn" id="cmd-close">Esc</button>
        </div>
        <input class="input" id="cmd-input" placeholder="输入关键词快速跳转：领航、巡检、记忆、评测、崩溃、设置..." style="margin-bottom:10px;" />
        <div id="cmd-results" style="max-height:290px;overflow-y:auto;display:flex;flex-direction:column;gap:4px;"></div>
      </div>`;
    document.body.appendChild(wrap);
    const close = () => wrap.remove();
    wrap.onclick = (e) => { if (e.target === wrap) close(); };
    wrap.querySelector('#cmd-close').onclick = close;

    const inp = wrap.querySelector('#cmd-input');
    const resEl = wrap.querySelector('#cmd-results');
    const draw = (q) => {
      const f = (q || '').trim().toLowerCase();
      const matched = entries.filter((it) => !f || (it.label + ' ' + it.sub).toLowerCase().includes(f));
      resEl.innerHTML = matched.map((it) => `
        <button class="rail-btn" data-go="${esc(it.path)}" style="justify-content:space-between;">
          <span>${esc(it.label)}</span>
          <span style="font-size:11.5px;color:var(--muted);">${esc(it.sub)}</span>
        </button>`).join('');
      resEl.querySelectorAll('[data-go]').forEach((b) => {
        b.onclick = () => { close(); onNavigate(b.dataset.go); };
      });
    };
    draw('');
    inp.oninput = () => draw(inp.value);
    inp.focus();
  }

  function openCreateModal(serverState, apiCall, onCreated, toast) {
    document.querySelector('.modal-backdrop')?.remove();
    let mode = 'agent';
    const wrap = document.createElement('div');
    wrap.className = 'modal-backdrop';

    const draw = () => {
      wrap.innerHTML = `
        <div class="modal-card">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
            <strong style="color:var(--fg-strong);">创建新的智能体或受控协作群聊</strong>
            <button class="btn" id="cr-close">✕</button>
          </div>
          <div class="modal-tabs">
            <button class="modal-tab ${mode === 'agent' ? 'active' : ''}" data-m="agent">新建智能体 (自动隔离工作区)</button>
            <button class="modal-tab ${mode === 'group' ? 'active' : ''}" data-m="group">新建受控群聊</button>
          </div>
          ${mode === 'agent' ? `
            <div style="display:flex;flex-direction:column;gap:10px;">
              <input class="input" id="cr-a-name" placeholder="智能体名称，如：投研助手、法务合规..." />
              <input class="input" id="cr-a-role" value="专项受控助手" placeholder="角色定位" />
              <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;">
                <select class="select" id="cr-a-shape">
                  <option value="star">星形头像 (star)</option>
                  <option value="spark">星芒头像 (spark)</option>
                  <option value="cloud">云朵头像 (cloud)</option>
                  <option value="hexagon">六边形 (hexagon)</option>
                </select>
                <select class="select" id="cr-a-color">
                  <option value="#8b5cf6">紫色 (#8b5cf6)</option>
                  <option value="#0ea5e9">青蓝 (#0ea5e9)</option>
                  <option value="#10b981">翠绿 (#10b981)</option>
                  <option value="#f59e0b">琥珀 (#f59e0b)</option>
                </select>
              </div>
              <textarea class="textarea" id="cr-a-prompt" rows="2" placeholder="Identity Prompt（可选）..."></textarea>
            </div>
          ` : `
            <div style="display:flex;flex-direction:column;gap:10px;">
              <input class="input" id="cr-g-name" placeholder="群聊名称，如：v0.4 发布双审群..." />
              <input class="input" id="cr-g-desc" placeholder="协作目标说明..." />
              <div style="font-size:12px;color:var(--muted);">勾选加入的智能体（预算上限默认 6 步）：</div>
              <div style="display:flex;flex-direction:column;gap:5px;max-height:150px;overflow-y:auto;">
                ${(serverState.agents || []).map((a) => `
                  <label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer;">
                    <input type="checkbox" class="cr-g-mem" value="${esc(a.id)}" checked />
                    <span>${esc(a.name)}</span>
                  </label>`).join('')}
              </div>
            </div>
          `}
          <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:14px;">
            <button class="btn" id="cr-cancel">取消</button>
            <button class="btn primary" id="cr-submit">立即创建</button>
          </div>
        </div>`;

      const close = () => wrap.remove();
      wrap.querySelector('#cr-close').onclick = close;
      wrap.querySelector('#cr-cancel').onclick = close;
      wrap.querySelectorAll('[data-m]').forEach((b) => {
        b.onclick = () => { mode = b.dataset.m; draw(); };
      });
      wrap.querySelector('#cr-submit').onclick = async () => {
        try {
          if (mode === 'agent') {
            const name = wrap.querySelector('#cr-a-name').value.trim();
            if (!name) { toast('请输入智能体名称'); return; }
            const res = await apiCall('/api/agents', {
              method: 'POST',
              body: JSON.stringify({
                name,
                roleLabel: wrap.querySelector('#cr-a-role').value.trim(),
                shape: wrap.querySelector('#cr-a-shape').value,
                color: wrap.querySelector('#cr-a-color').value,
                systemPrompt: wrap.querySelector('#cr-a-prompt').value.trim(),
              }),
            });
            close();
            toast(`已创建智能体「${name}」及隔离工作区 ${res.workspaceId}`);
            onCreated(res.state, `/chat/${res.createdAgentId}`);
          } else {
            const name = wrap.querySelector('#cr-g-name').value.trim();
            const members = [...wrap.querySelectorAll('.cr-g-mem:checked')].map((el) => el.value);
            if (!name || !members.length) { toast('请填写群聊名称并至少选 1 位成员'); return; }
            const res = await apiCall('/api/groups', {
              method: 'POST',
              body: JSON.stringify({
                name,
                description: wrap.querySelector('#cr-g-desc').value.trim(),
                memberIds: members,
                maxBudget: 6,
              }),
            });
            close();
            toast(`已创建受控群聊「${name}」`);
            onCreated(res.state, `/group/${res.createdGroupId}`);
          }
        } catch (err) {
          toast(err.message);
        }
      };
    };

    wrap.onclick = (e) => { if (e.target === wrap) wrap.remove(); };
    document.body.appendChild(wrap);
    draw();
  }

  return {
    agentAvatar,
    renderCrashDrillBar,
    renderCrossGrantsPanel,
    renderWorkView,
    renderSettingsView,
    openCommandPalette,
    openCreateModal,
  };
})();
