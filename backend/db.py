"""SQLite (WAL + FTS5) storage layer for DotTeam Workbench.

Implements genuine server-side state persistence for:
1. Isolated Workspaces & Workspace Memory v2 (CAS revisioning, audit versions, Tombstone soft-delete, FTS5 search)
2. Agents & 3-tier Policy Gates (READ_AUTO / CALL_INTENT / BLOCKED)
3. 1-on-1 Conversations with tool traces & storeRevision provenance
4. Multi-Agent Controlled Groups (used_budget / max_budget & pending-approval slot yielding)
5. Parameter-bound Call Intents (canonical JSON SHA-256 lock & single-execution receipt)
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "workbench.db"


def now_hm() -> str:
    return datetime.now().strftime("%H:%M")


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def canonical_params_sha256(tool_name: str, params: dict) -> str:
    payload = json.dumps(
        {"tool": tool_name, "params": params},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def get_db_path() -> Path:
    env_path = os.environ.get("WORKBENCH_DB_PATH")
    path = Path(env_path) if env_path else DEFAULT_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def get_conn(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    target = db_path or get_db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS owner_profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    preferred_address TEXT NOT NULL,
    follow_up_mode TEXT NOT NULL DEFAULT 'queue',
    theme TEXT NOT NULL DEFAULT 'dark'
);

CREATE TABLE IF NOT EXISTS workspaces (
    workspace_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    store_revision INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role_label TEXT NOT NULL,
    shape TEXT NOT NULL,
    color TEXT NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0,
    model_label TEXT NOT NULL,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    execution_mode TEXT NOT NULL DEFAULT 'host',
    skills_json TEXT NOT NULL,
    mcps_json TEXT NOT NULL,
    policy_gates_json TEXT NOT NULL,
    description TEXT NOT NULL,
    quick_prompts_json TEXT NOT NULL,
    system_prompt TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_items (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    kind TEXT NOT NULL CHECK (kind IN ('fact', 'decision', 'lesson', 'open_loop')),
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    canonical_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'deleted')),
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    provenance_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL REFERENCES memory_items(id),
    revision INTEGER NOT NULL,
    change_type TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    item_id UNINDEXED,
    workspace_id UNINDEXED,
    title,
    content,
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS call_intents (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    group_id TEXT,
    category_label TEXT NOT NULL,
    title TEXT NOT NULL,
    subtitle TEXT NOT NULL,
    description TEXT NOT NULL,
    boundary_note TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    params_json TEXT NOT NULL,
    params_sha256 TEXT NOT NULL,
    auditor_verdict TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    execution_receipt_json TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    tool_traces_json TEXT NOT NULL DEFAULT '[]',
    approval_id TEXT,
    memory_badge TEXT NOT NULL DEFAULT '',
    model_badge TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_groups (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    member_ids_json TEXT NOT NULL,
    used_budget INTEGER NOT NULL DEFAULT 0,
    max_budget INTEGER NOT NULL DEFAULT 6
);

CREATE TABLE IF NOT EXISTS group_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL REFERENCES chat_groups(id),
    event_text TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS group_messages (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES chat_groups(id),
    author_kind TEXT NOT NULL CHECK (author_kind IN ('user', 'agent')),
    agent_id TEXT,
    handoff_tag TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    mentions_json TEXT NOT NULL DEFAULT '[]',
    approval_id TEXT,
    model_badge TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS durable_runs (
    run_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    idempotency_key TEXT UNIQUE,
    request_sha256 TEXT NOT NULL,
    user_prompt TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN (
            'checkpointed',
            'running',
            'awaiting_approval',
            'ambiguous_frozen',
            'completed',
            'failed'
        )
    ),
    pending_intent_id TEXT,
    steer_note TEXT,
    freeze_reason TEXT,
    writer_lock_active INTEGER NOT NULL DEFAULT 0,
    recalled_store_revision INTEGER NOT NULL DEFAULT 0,
    final_reply TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES durable_runs(run_id),
    step_index INTEGER NOT NULL,
    phase TEXT NOT NULL,
    tool_name TEXT,
    side_effect_class TEXT NOT NULL DEFAULT 'READ_ONLY',
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(run_id, step_index)
);

CREATE TABLE IF NOT EXISTS context_compactions (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    token_budget INTEGER NOT NULL,
    tokens_before INTEGER NOT NULL,
    tokens_after INTEGER NOT NULL,
    evicted_turns INTEGER NOT NULL,
    kept_recent_turns INTEGER NOT NULL,
    summary_xml TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trace_spans (
    span_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    span_name TEXT NOT NULL,
    duration_ms REAL NOT NULL,
    payload_bytes INTEGER NOT NULL,
    truncated_bytes INTEGER NOT NULL DEFAULT 0,
    exporter_status TEXT NOT NULL,
    attributes_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_runs (
    eval_id TEXT PRIMARY KEY,
    suite_name TEXT NOT NULL,
    total_cases INTEGER NOT NULL,
    passed_cases INTEGER NOT NULL,
    pass_rate REAL NOT NULL,
    metrics_json TEXT NOT NULL,
    ablation_comparison_json TEXT NOT NULL,
    cases_json TEXT NOT NULL,
    duration_ms REAL NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_cross_grants (
    grant_id TEXT PRIMARY KEY,
    source_workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    source_item_id TEXT NOT NULL REFERENCES memory_items(id),
    pinned_revision INTEGER NOT NULL,
    target_workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    created_at TEXT NOT NULL,
    UNIQUE(source_item_id, target_workspace_id)
);

CREATE TABLE IF NOT EXISTS personal_goals (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    title TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('running', 'completed', 'paused')),
    status_label TEXT NOT NULL,
    used_runs INTEGER NOT NULL DEFAULT 1,
    max_runs INTEGER NOT NULL DEFAULT 5,
    criteria_json TEXT NOT NULL,
    runs_json TEXT NOT NULL,
    promoted_memory_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cron_routines (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    title TEXT NOT NULL,
    cron_expr TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused')),
    delivery_channel TEXT NOT NULL,
    last_run TEXT NOT NULL
);
"""


def init_and_seed_db(db_path: Path | None = None, force_reset: bool = False) -> None:
    with get_conn(db_path) as conn:
        if force_reset:
            for tbl in [
                "cron_routines",
                "personal_goals",
                "memory_cross_grants",
                "eval_runs",
                "trace_spans",
                "context_compactions",
                "run_checkpoints",
                "durable_runs",
                "group_messages",
                "group_events",
                "chat_groups",
                "messages",
                "call_intents",
                "memory_fts",
                "memory_versions",
                "memory_items",
                "agents",
                "workspaces",
                "owner_profile",
            ]:
                conn.execute(f"DROP TABLE IF EXISTS {tbl};")

        conn.executescript(SCHEMA_SQL)

        existing = conn.execute("SELECT COUNT(*) AS c FROM agents").fetchone()["c"]
        if existing > 0:
            return

        ts = now_hm()
        conn.execute(
            "INSERT INTO owner_profile (id, preferred_address, follow_up_mode, theme) VALUES (1, 'Leo', 'queue', 'dark')"
        )

        workspaces = [
            ("ws:main", "主协调工作区 (ws:main)", 3),
            ("ws:codeforge", "研发与发布工作区 (ws:codeforge)", 2),
            ("ws:inspector", "工业质检与排产工作区 (ws:inspector)", 2),
            ("ws:sentinel", "独立只读合规工作区 (ws:sentinel)", 1),
        ]
        for ws_id, label, rev in workspaces:
            conn.execute(
                "INSERT INTO workspaces (workspace_id, label, store_revision, created_at) VALUES (?, ?, ?, ?)",
                (ws_id, label, rev, now_iso()),
            )

        agents = [
            {
                "id": "linghang",
                "name": "领航 · 主协调员",
                "role_label": "个人主协调员 · 任务分派与记忆治理",
                "shape": "blob",
                "color": "#3b82f6",
                "is_default": 1,
                "model_label": "Harness · Dual-Engine",
                "workspace_id": "ws:main",
                "execution_mode": "host",
                "skills": ["owner-profile", "workspace-memory-v2", "handoff-coordinator"],
                "mcps": ["mcp__harness__memory", "mcp__harness__scheduler"],
                "policy_gates": {
                    "readAuto": "自动只读召回 ws:main 工作区记忆、汇总各专项智能体进度。",
                    "approval": "写入归档报告、跨渠道外发通知必须绑定参数 SHA-256 摘要经单次签批。",
                    "blocked": "物理不挂载未授权隔离工作区写接口，严禁绕过群聊 Handoff 预算直接循环调度。",
                },
                "description": "统筹日常研发委托、工作区长期记忆与多智能体受控协同。",
                "quick_prompts": [
                    "记住：以后技术汇报先给核心结论，并附带可运行验证结果",
                    "请生成本周 Agent Harness 发布归档审批单（触发 Call Intent）",
                ],
                "system_prompt": "你是个人主协调员「领航」，严格遵循工作区记忆中的汇报偏好与工程验证规范。",
            },
            {
                "id": "zhuma",
                "name": "筑码 · 全栈工程",
                "role_label": "后端与 Agent Harness 研发专家",
                "shape": "hexagon",
                "color": "#0ea5e9",
                "is_default": 0,
                "model_label": "Harness · Dual-Engine",
                "workspace_id": "ws:codeforge",
                "execution_mode": "host",
                "skills": ["sqlite-cas-audit", "api-contract-check", "release-gate"],
                "mcps": ["filesystem-readonly", "pytest-runner-scoped"],
                "policy_gates": {
                    "readAuto": "只读扫描代码仓契约、读取 SQLite WAL/FTS5 诊断指标与单测日志。",
                    "approval": "执行发布变更单或归档上线配置须生成 Call Intent 并核验参数哈希。",
                    "blocked": "物理不挂载生产库 DROP/TRUNCATE 与无审批直接推送远端主干工具。",
                },
                "description": "负责乐观锁并发校验、API 幂等设计与自动化测试验收。",
                "quick_prompts": [
                    "解释为什么 409 revision_conflict 时前端不能自动静默重试覆盖",
                    "提交 v0.2 生产配置变更审批单（触发参数哈希锁）",
                ],
                "system_prompt": "你是全栈研发智能体「筑码」，重视幂等性、乐观锁并发安全与可验证测试。",
            },
            {
                "id": "xunjian",
                "name": "巡检 · 工业质检顾问",
                "role_label": "视觉缺陷排查与产线换线推演",
                "shape": "square",
                "color": "#f59e0b",
                "is_default": 0,
                "model_label": "Harness · Dual-Engine",
                "workspace_id": "ws:inspector",
                "execution_mode": "host",
                "skills": ["defect-threshold-eval", "batch-trace-readonly", "reschedule-sim"],
                "mcps": ["edge-inspection-csv", "mes-readonly-bridge"],
                "policy_gates": {
                    "readAuto": "只读读取边缘端视觉分割量测脱敏统计与批次流转台账。",
                    "approval": "冻结异常可疑批次复检与下发换线排产单须经质检双审与人工签批。",
                    "blocked": "物理不挂载底层 PLC 实时控制总线写入工具，对 uncertain 回执严禁盲目自动重放。",
                },
                "description": "串联视觉检测阈值告警与批次追溯，将推演权与产线写执行权彻底分离。",
                "quick_prompts": [
                    "排查 LOT-2026-12A 表面划痕检出率异常波动原因",
                    "申请冻结可疑批次 LOT-2026-12A 并生成复检工单（触发 Call Intent）",
                ],
                "system_prompt": "你是工业质检顾问「巡检」，严守不触碰 PLC 控制总线与可疑批次双审原则。",
            },
            {
                "id": "shouzheng",
                "name": "守正 · 独立质检官",
                "role_label": "永久零写权限 · 反向证据链挑刺",
                "shape": "clover",
                "color": "#10b981",
                "is_default": 0,
                "model_label": "Harness · Dual-Engine",
                "workspace_id": "ws:sentinel",
                "execution_mode": "docker-readonly",
                "skills": ["adversarial-evidence-audit", "policy-boundary-check"],
                "mcps": ["compliance-rules-readonly"],
                "policy_gates": {
                    "readAuto": "只读核验业务智能体提交的证据链、过渡区样本覆盖率与安全红线。",
                    "approval": "仅在反向挑刺通过后签署 VERIFIED_PASS 审计戳，辅助人类终审。",
                    "blocked": "永久零外部写权限；物理不挂载任何工单下发、代码合入或通知外发工具。",
                },
                "description": "独立零写权限质检智能体，在多智能体群聊中专门执行对抗式边界核查。",
                "quick_prompts": [
                    "核查当前待审批 Call Intent 是否满足全部只读红线与过渡样本要求",
                ],
                "system_prompt": "你是独立质检官「守正」，永久零写权限，专门对其他智能体的方案做反向挑刺审查。",
            },
        ]

        for a in agents:
            conn.execute(
                """
                INSERT INTO agents (
                    id, name, role_label, shape, color, is_default, model_label,
                    workspace_id, execution_mode, skills_json, mcps_json,
                    policy_gates_json, description, quick_prompts_json, system_prompt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    a["id"],
                    a["name"],
                    a["role_label"],
                    a["shape"],
                    a["color"],
                    a["is_default"],
                    a["model_label"],
                    a["workspace_id"],
                    a["execution_mode"],
                    json.dumps(a["skills"], ensure_ascii=False),
                    json.dumps(a["mcps"], ensure_ascii=False),
                    json.dumps(a["policy_gates"], ensure_ascii=False),
                    a["description"],
                    json.dumps(a["quick_prompts"], ensure_ascii=False),
                    a["system_prompt"],
                ),
            )

        seed_memories = [
            (
                "mem-main-1",
                "ws:main",
                "fact",
                "工程汇报与交付格式偏好",
                "每次输出先给核心结论，再列出已执行的验证手段与回滚方案，杜绝把未验证代码标为完成。",
                "owner.delivery_verification_rule",
                1,
                {"sourceType": "user_explicit", "sessionId": "seed_boot", "actor": "Leo"},
            ),
            (
                "mem-main-2",
                "ws:main",
                "decision",
                "工作区记忆严格物理隔离策略",
                "不同智能体的工作区记忆默认不跨区隐式共享，防止单点错误推断静默污染全局上下文。",
                "arch.workspace_isolation_policy",
                1,
                {"sourceType": "arch_policy", "sessionId": "seed_boot", "actor": "system"},
            ),
            (
                "mem-main-3",
                "ws:main",
                "open_loop",
                "待完成：多智能体受控群聊双审压测归档",
                "需在完成乐观锁 409 冲突回归与 SHA-256 参数篡改拦截测试后，签批生成评测归档回执。",
                "sprint.dual_audit_eval_gate",
                1,
                {"sourceType": "agent_runtime", "sessionId": "seed_boot", "actor": "linghang"},
            ),
            (
                "mem-code-1",
                "ws:codeforge",
                "lesson",
                "CAS 409 冲突严禁客户端静默覆盖",
                "当 PATCH 返回 409 revision_conflict 时，前端必须保护本地未保存草稿并展示服务端新版供人工合并。",
                "eng.cas_409_draft_protection",
                1,
                {"sourceType": "agent_runtime", "sessionId": "seed_code", "actor": "zhuma"},
            ),
            (
                "mem-code-2",
                "ws:codeforge",
                "fact",
                "外部写工具四级模糊失败冻结原则",
                "外部写调用若超时或断连导致执行结果 uncertain，必须进入冻结态等待人工对账，禁止后台盲目重试。",
                "eng.uncertain_freeze_rule",
                1,
                {"sourceType": "arch_policy", "sessionId": "seed_code", "actor": "zhuma"},
            ),
            (
                "mem-insp-1",
                "ws:inspector",
                "fact",
                "异常批次隔离须覆盖前后 15 分钟过渡样本",
                "表面缺陷检出超阈值时，冻结范围除核心告警件外，必须包含阈值漂移前后 15 分钟过渡区样本（+20 件）。",
                "qa.transition_window_rule",
                1,
                {"sourceType": "qa_standard", "sessionId": "seed_insp", "actor": "xunjian"},
            ),
            (
                "mem-insp-2",
                "ws:inspector",
                "lesson",
                "OT 工业控制层物理零挂载红线",
                "排产顾问仅允许向 MES 提交只读分析或经签批的复检申请单，严禁挂载任何直写产线设备参数接口。",
                "qa.ot_zero_mount_boundary",
                1,
                {"sourceType": "qa_standard", "sessionId": "seed_insp", "actor": "xunjian"},
            ),
            (
                "mem-sent-1",
                "ws:sentinel",
                "fact",
                "独立质检官 VERIFIED_PASS 签发条件",
                "必须同时核验：① 过渡样本已纳入隔离清单；② 无越权写接口调用；③ 参数 SHA-256 摘要已锁定。",
                "audit.verified_pass_checklist",
                1,
                {"sourceType": "compliance_spec", "sessionId": "seed_sent", "actor": "shouzheng"},
            ),
        ]

        for mid, ws_id, kind, title, content, ckey, rev, prov in seed_memories:
            conn.execute(
                """
                INSERT INTO memory_items (
                    id, workspace_id, kind, title, content, canonical_key,
                    status, revision, updated_at, provenance_json
                ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                """,
                (mid, ws_id, kind, title, content, ckey, rev, ts, json.dumps(prov, ensure_ascii=False)),
            )
            conn.execute(
                """
                INSERT INTO memory_versions (item_id, revision, change_type, title, content, actor, created_at)
                VALUES (?, 1, 'create', ?, ?, ?, ?)
                """,
                (mid, title, content, prov["actor"], ts),
            )
            conn.execute(
                "INSERT INTO memory_fts (item_id, workspace_id, title, content) VALUES (?, ?, ?, ?)",
                (mid, ws_id, title, content),
            )

        # Seed one Parameter-Bound Call Intent (SHA-256 locked)
        intent_params = {
            "batch_id": "LOT-2026-12A",
            "core_count": 120,
            "transition_buffer_count": 20,
            "total_quarantine_pcs": 140,
            "target_system": "MES_QUALITY_HOLD_QUEUE",
            "plc_direct_write": "BLOCKED_NOT_MOUNTED",
        }
        intent_tool = "mes_submit_quarantine_ticket"
        intent_sha = canonical_params_sha256(intent_tool, intent_params)

        conn.execute(
            """
            INSERT INTO call_intents (
                id, agent_id, group_id, category_label, title, subtitle,
                description, boundary_note, tool_name, params_json, params_sha256,
                auditor_verdict, status, execution_receipt_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?)
            """,
            (
                "ci-lot-12a",
                "xunjian",
                "grp-qa-dual-audit",
                "Call Intent 参数摘要绑定审批 · 质检隔离",
                "冻结可疑批次 LOT-2026-12A（含过渡区共 140 件）并提交复检单",
                "经「守正 · 独立质检官」反向核验签署 VERIFIED_PASS · 参数已 SHA-256 锁定",
                "仅向 MES 质量待检队列提交复检冻结申请；签批时后端强制校验 expected_params_sha256，任何参数篡改或重复提交均会被 409 拦截。",
                "OT 物理隔离：巡检与守正均未挂载任何设备控制写接口。",
                intent_tool,
                json.dumps(intent_params, ensure_ascii=False, indent=2),
                intent_sha,
                "VERIFIED_PASS (by 守正 · 独立质检官)",
                ts,
            ),
        )

        # Seed 1-on-1 messages for coordinator 'linghang'
        conn.execute(
            """
            INSERT INTO messages (id, agent_id, role, content, tool_traces_json, approval_id, memory_badge, model_badge, created_at)
            VALUES (?, 'linghang', 'user', ?, '[]', NULL, '', '', ?)
            """,
            (
                "msg-seed-1",
                "帮我盘点当前工作区有哪些已生效的工程规范记忆，以及团队里有什么需要我审批的事项？",
                ts,
            ),
        )
        traces = [
            {"tool": "workspace_memory_search(ws='ws:main', fts='*')", "summary": "召回 3 条活跃记忆 (storeRevision #3)"},
            {"tool": "call_intent_list_pending()", "summary": "检索到 1 项待签批参数锁定请求 (ci-lot-12a)"},
        ]
        conn.execute(
            """
            INSERT INTO messages (id, agent_id, role, content, tool_traces_json, approval_id, memory_badge, model_badge, created_at)
            VALUES (?, 'linghang', 'assistant', ?, ?, NULL, ?, ?, ?)
            """,
            (
                "msg-seed-2",
                "**核心结论**：当前 `ws:main` 工作区共有 **3 条活跃记忆**（版本 `r3`），团队中有 **1 项高风险 Call Intent 待你签批**（`ci-lot-12a`：冻结批次 `LOT-2026-12A` 共 140 件，已通过「守正」独立质检双审）。\n\n**可执行验证动作**：\n1. 点击左侧 **「待审批队列」** 可核验 `SHA-256` 参数摘要并执行单次签批；\n2. 点击左侧 **「工作区记忆 v2」** 可实测 **FTS5 全文检索**、**模拟并发抢写触发真实 HTTP 409 冲突** 以及 **Tombstone 墓碑软删**。",
                json.dumps(traces, ensure_ascii=False),
                "读取记忆 r3 · FTS5",
                "Scripted Harness · SQLite WAL",
                ts,
            ),
        )

        # Seed Controlled Multi-Agent Group
        conn.execute(
            """
            INSERT INTO chat_groups (id, name, description, member_ids_json, used_budget, max_budget)
            VALUES (?, ?, ?, ?, 2, 6)
            """,
            (
                "grp-qa-dual-audit",
                "视觉质检异常与批次隔离双审群",
                "巡检（缺陷调查）+ 守正（零写权限反向挑刺）+ 领航（汇总生成参数锁定审批单）",
                json.dumps(["linghang", "xunjian", "shouzheng"], ensure_ascii=False),
            ),
        )
        events = [
            f"{ts} · 群聊初始化：授予 3 位智能体受控协作权限（单轮 Handoff 预算上限 6 步）",
            f"{ts} · Handoff #1（预算 1/6）：巡检 读取边缘脱敏 CSV，初拟隔离核心告警件 120 件",
            f"{ts} · Handoff #2（预算 2/6）：守正 反向挑刺拦截，依据记忆 r1 要求补齐前后 15 分钟过渡样本 (+20 件 = 140 件)，复核后签署 VERIFIED_PASS",
            f"{ts} · 审批让槽挂起：已生成 Call Intent [ci-lot-12a]，在人类完成审批前自动锁止新 Handoff 防止群聊失控",
        ]
        for ev in events:
            conn.execute(
                "INSERT INTO group_events (group_id, event_text, created_at) VALUES ('grp-qa-dual-audit', ?, ?)",
                (ev, ts),
            )

        g_msgs = [
            (
                "gm-1",
                "user",
                None,
                "",
                "@巡检 @守正 二号产线 LOT-2026-12A 表面划痕检出率超标，请按隔离规范完成双审并生成签批单。",
                ["xunjian", "shouzheng"],
                None,
                "",
            ),
            (
                "gm-2",
                "agent",
                "xunjian",
                "受控 Handoff #1",
                "已拉取边缘视觉量测台账：`LOT-2026-12A` 共有 **120 件**核心超标样本，结合 `ws:inspector` 规范已补充前后 15 分钟过渡区 **+20 件（合计 140 件）**，提请 `@守正` 独立复核。",
                [],
                None,
                "Harness · 预算 1/6",
            ),
            (
                "gm-3",
                "agent",
                "shouzheng",
                "对抗质检 #2 · VERIFIED_PASS",
                "**反向证据链核查通过（`VERIFIED_PASS`）**：\n- 过渡样本（+20 件）已完整覆盖；\n- 目标工具 `mes_submit_quarantine_ticket` 仅写 MES 待检队列，未触碰 PLC 禁区；\n- 参数 `SHA-256` 已锁定，现挂起群聊发言槽等待人工终审。",
                [],
                "ci-lot-12a",
                "Harness · 预算 2/6",
            ),
        ]
        for gid_m, ak, aid, htag, body, ments, apid, mbadge in g_msgs:
            conn.execute(
                """
                INSERT INTO group_messages (
                    id, group_id, author_kind, agent_id, handoff_tag,
                    content, mentions_json, approval_id, model_badge, created_at
                ) VALUES (?, 'grp-qa-dual-audit', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (gid_m, ak, aid, htag, body, json.dumps(ments, ensure_ascii=False), apid, mbadge, ts),
            )

        # Seed Cross-Workspace Version-Pinned Grant (ws:main mem-main-1 r1 -> ws:codeforge)
        conn.execute(
            """
            INSERT INTO memory_cross_grants (
                grant_id, source_workspace_id, source_item_id, pinned_revision, target_workspace_id, created_at
            ) VALUES ('grt-main1-to-code', 'ws:main', 'mem-main-1', 1, 'ws:codeforge', ?)
            """,
            (now_iso(),),
        )

        # Seed Personal Goals & Cron Routines (#/work view)
        goals_seed = [
            (
                "goal-harness-v04",
                "zhuma",
                "完成 Agent Harness 四层核心机制闭环与 18 项回归压测",
                "running",
                "进行中 · 已绑定 Durable 检查点预算 (2/5)",
                2,
                5,
                [
                    {"text": "落地 SQLite FTS5 + CAS 409 草稿保护与跨区版本绑定失效", "done": True},
                    {"text": "落地原生 Function Calling 多轮工具循环与强杀 Crash Recovery", "done": True},
                    {"text": "跑通干净快照回归评测并沉淀为长期工程经验记忆", "done": False},
                ],
                [
                    {"status": "Step #2 崩溃恢复扫描核验通过", "time": ts, "summary": "已验证只读断点自动续跑、外部写断点自动冻结防重入。"},
                    {"status": "Step #1 初始预算账本建立", "time": ts, "summary": "分配最大调度步数 5 步，绑定工作区 ws:codeforge。"},
                ],
            ),
            (
                "goal-lot-audit",
                "xunjian",
                "二号产线 LOT-2026-12A 划痕超标批次隔离与双审归档",
                "running",
                "双审已通过 (VERIFIED_PASS) · 等待人工签批 Call Intent (2/4)",
                2,
                4,
                [
                    {"text": "读取边缘脱敏统计并补齐前后 15 分钟过渡区 (+20 件)", "done": True},
                    {"text": "独立质检官「守正」反向挑刺签署 VERIFIED_PASS", "done": True},
                    {"text": "人工核对 SHA-256 指纹完成单次复检单签批", "done": False},
                ],
                [
                    {"status": "双 Agent 对抗审查完成", "time": ts, "summary": "已锁定参数 SHA-256 并挂起等待签批 ci-lot-12a。"},
                ],
            ),
        ]
        for gid, aid, gtitle, gstate, glabel, gused, gmax, gcrit, gruns in goals_seed:
            conn.execute(
                """
                INSERT INTO personal_goals (
                    id, agent_id, title, state, status_label, used_runs, max_runs,
                    criteria_json, runs_json, promoted_memory_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    gid,
                    aid,
                    gtitle,
                    gstate,
                    glabel,
                    gused,
                    gmax,
                    json.dumps(gcrit, ensure_ascii=False),
                    json.dumps(gruns, ensure_ascii=False),
                    now_iso(),
                ),
            )

        routines_seed = [
            (
                "rtn-evening-digest",
                "linghang",
                "工作日晚 20:30 未结目标与待审批清单汇总",
                "30 20 * * 1-5",
                "Asia/Shanghai",
                "active",
                "工作台通知 & 飞书只读卡片",
                f"昨日 20:30 · 已汇总投递 (记忆只读挂载)",
            ),
            (
                "rtn-snapshot-eval",
                "zhuma",
                "每日凌晨干净快照 6 用例回归评测巡检",
                "0 2 * * *",
                "Asia/Shanghai",
                "active",
                "评测账本 (eval_runs)",
                f"今日 02:00 · 6/6 PASS (100%)",
            ),
        ]
        for rid, raid, rtitle, rcron, rtz, rst, rdeliv, rlast in routines_seed:
            conn.execute(
                """
                INSERT INTO cron_routines (
                    id, agent_id, title, cron_expr, timezone, status, delivery_channel, last_run
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (rid, raid, rtitle, rcron, rtz, rst, rdeliv, rlast),
            )
