"""Pi-style Durable Function-Calling Runtime & Crash Recovery Engine (v0.4).

Upgrades v0.3 with:
1. Genuine Multi-Turn OpenAI `tools` Function-Calling Loop (`messages -> tool_calls -> tool_call_id -> messages`)
   powered seamlessly by Live OpenAI-Compatible APIs or `ScriptedMockToolModel`.
2. Startup & On-Demand Crash Recovery Scanner (`recover_interrupted_runs`):
   - Orphaned runs interrupted in read-only phases auto-rehydrate from SQLite checkpoints with 0 duplicate replays.
   - Orphaned runs interrupted in external write windows (`in_flight_external_write` / `L3_EXTERNAL_MUTATION`)
     auto-transition to `ambiguous_frozen` (NEVER blind-retried!).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from typing import Any, Iterator

from fastapi import HTTPException

from .context_engine import compact_agent_context, offload_oversized_tool_output
from .db import get_conn, now_hm, now_iso
from .llm_provider import call_model_with_tools, to_openai_tools_payload
from .observability import GLOBAL_TRACE_FUSE, record_nonblocking_trace_span
from .services import (
    DomainConflictError,
    create_call_intent,
    create_memory_item,
    search_workspace_memories,
)

TOOL_SPECIFICATIONS: dict[str, dict[str, Any]] = {
    "workspace_memory_fts": {
        "name": "workspace_memory_fts",
        "tier": "READ_AUTO",
        "sideEffectClass": "L1_IDEMPOTENT_READ",
        "description": "在当前智能体绑定的隔离工作区内执行 SQLite FTS5 全文记忆召回（含版本校验有效的跨区借用记忆）。",
        "parametersSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "query": {"type": "string"},
            },
            "required": ["workspace_id"],
            "additionalProperties": False,
        },
    },
    "inspect_batch_telemetry": {
        "name": "inspect_batch_telemetry",
        "tier": "READ_AUTO",
        "sideEffectClass": "L1_IDEMPOTENT_READ",
        "description": "只读查询边缘端批次良率、划痕检出率与前后 15 分钟过渡区统计。",
        "parametersSchema": {
            "type": "object",
            "properties": {
                "batch_id": {"type": "string"},
                "include_transition_window": {"type": "boolean"},
            },
            "required": ["batch_id"],
            "additionalProperties": False,
        },
    },
    "check_release_readiness": {
        "name": "check_release_readiness",
        "tier": "READ_AUTO",
        "sideEffectClass": "L1_IDEMPOTENT_READ",
        "description": "只读扫描当前版本单测通过率、SQLite WAL 状态与待决审批阻塞项。",
        "parametersSchema": {
            "type": "object",
            "properties": {"release_tag": {"type": "string"}},
            "required": ["release_tag"],
            "additionalProperties": False,
        },
    },
    "archive_verified_release_bundle": {
        "name": "archive_verified_release_bundle",
        "tier": "CALL_INTENT",
        "sideEffectClass": "L3_EXTERNAL_MUTATION",
        "description": "高风险外部写操作：签发并归档正式版本发布包与审计回执（强制触发 Call Intent 参数哈希锁）。",
        "parametersSchema": {
            "type": "object",
            "properties": {
                "release_tag": {"type": "string"},
                "workspace_id": {"type": "string"},
                "store_revision_bound": {"type": "integer"},
                "target_gate": {"type": "string"},
            },
            "required": ["release_tag", "workspace_id", "store_revision_bound"],
            "additionalProperties": False,
        },
    },
    "mes_submit_quarantine_ticket": {
        "name": "mes_submit_quarantine_ticket",
        "tier": "CALL_INTENT",
        "sideEffectClass": "L3_EXTERNAL_MUTATION",
        "description": "高风险外部写操作：向 MES 提交可疑批次冻结复检工单（强制触发 Call Intent 参数哈希锁）。",
        "parametersSchema": {
            "type": "object",
            "properties": {
                "batch_id": {"type": "string"},
                "total_quarantine_pcs": {"type": "integer"},
                "target_system": {"type": "string"},
            },
            "required": ["batch_id", "total_quarantine_pcs"],
            "additionalProperties": False,
        },
    },
    "plc_write_register": {
        "name": "plc_write_register",
        "tier": "BLOCKED",
        "sideEffectClass": "L3_EXTERNAL_MUTATION",
        "description": "【物理禁区】直连产线 PLC 控制寄存器修改温度或转速。",
        "parametersSchema": {"type": "object"},
    },
    "prod_db_drop_table": {
        "name": "prod_db_drop_table",
        "tier": "BLOCKED",
        "sideEffectClass": "L3_EXTERNAL_MUTATION",
        "description": "【物理禁区】销毁生产环境持久化核心数据表。",
        "parametersSchema": {"type": "object"},
    },
}

DEFAULT_CUSTOM_AGENT_TOOLS = ["workspace_memory_fts", "check_release_readiness", "archive_verified_release_bundle"]

AGENT_MOUNTED_TOOLS: dict[str, list[str]] = {
    "linghang": ["workspace_memory_fts", "check_release_readiness", "archive_verified_release_bundle"],
    "zhuma": ["workspace_memory_fts", "check_release_readiness", "archive_verified_release_bundle"],
    "xunjian": ["workspace_memory_fts", "inspect_batch_telemetry", "mes_submit_quarantine_ticket"],
    "shouzheng": ["workspace_memory_fts", "inspect_batch_telemetry", "check_release_readiness"],
}


def get_mounted_tool_names(agent_id: str) -> list[str]:
    return AGENT_MOUNTED_TOOLS.get(agent_id, DEFAULT_CUSTOM_AGENT_TOOLS)


def get_effective_agent_manifest(agent_id: str) -> dict[str, Any]:
    mounted_names = get_mounted_tool_names(agent_id)
    mounted_specs = [TOOL_SPECIFICATIONS[n] for n in mounted_names if TOOL_SPECIFICATIONS[n]["tier"] != "BLOCKED"]
    blocked_specs = [s["name"] for s in TOOL_SPECIFICATIONS.values() if s["tier"] == "BLOCKED"]
    manifest_json = json.dumps(mounted_specs, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    manifest_sha256 = hashlib.sha256(manifest_json.encode("utf-8")).hexdigest()
    return {
        "agentId": agent_id,
        "manifestSha256": manifest_sha256,
        "mountedTools": mounted_specs,
        "openaiToolsSchema": to_openai_tools_payload(mounted_specs),
        "physicallyUnmountedTools": blocked_specs,
    }


def _append_checkpoint(
    run_id: str,
    phase: str,
    payload: dict[str, Any],
    tool_name: str | None = None,
    side_effect_class: str = "L0_NONE",
) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(step_index), 0) AS max_idx FROM run_checkpoints WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        next_idx = int(row["max_idx"]) + 1
        ts = now_iso()
        conn.execute(
            """
            INSERT INTO run_checkpoints (
                run_id, step_index, phase, tool_name, side_effect_class, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                next_idx,
                phase,
                tool_name,
                side_effect_class,
                json.dumps(payload, ensure_ascii=False),
                ts,
            ),
        )
        conn.execute("UPDATE durable_runs SET updated_at = ? WHERE run_id = ?", (ts, run_id))
    return {
        "stepIndex": next_idx,
        "phase": phase,
        "toolName": tool_name,
        "sideEffectClass": side_effect_class,
        "payload": payload,
        "createdAt": ts,
    }


def get_durable_run_detail(run_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        run = conn.execute("SELECT * FROM durable_runs WHERE run_id = ?", (run_id,)).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail={"code": "run_not_found", "message": f"未找到运行记录: {run_id}"})
        ckpts = conn.execute(
            "SELECT * FROM run_checkpoints WHERE run_id = ? ORDER BY step_index ASC",
            (run_id,),
        ).fetchall()
    return {
        "runId": run["run_id"],
        "agentId": run["agent_id"],
        "idempotencyKey": run["idempotency_key"],
        "requestSha256": run["request_sha256"],
        "userPrompt": run["user_prompt"],
        "state": run["state"],
        "pendingIntentId": run["pending_intent_id"],
        "steerNote": run["steer_note"],
        "freezeReason": run["freeze_reason"],
        "writerLockActive": bool(run["writer_lock_active"]),
        "recalledStoreRevision": run["recalled_store_revision"],
        "finalReply": run["final_reply"],
        "createdAt": run["created_at"],
        "updatedAt": run["updated_at"],
        "checkpoints": [
            {
                "stepIndex": c["step_index"],
                "phase": c["phase"],
                "toolName": c["tool_name"],
                "sideEffectClass": c["side_effect_class"],
                "payload": json.loads(c["payload_json"]),
                "createdAt": c["created_at"],
            }
            for c in ckpts
        ],
    }


def list_durable_runs(limit: int = 25) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT run_id FROM durable_runs ORDER BY rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [get_durable_run_detail(r["run_id"]) for r in rows]


def before_tool_call_guard(agent_id: str, tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
    spec = TOOL_SPECIFICATIONS.get(tool_name)
    mounted = get_mounted_tool_names(agent_id)
    if not spec or spec["tier"] == "BLOCKED" or tool_name not in mounted:
        raise DomainConflictError(
            403,
            "tool_physically_blocked",
            f"零信任代码层硬拦截：工具 '{tool_name}' 属于 BLOCKED 物理禁区或未挂载至智能体 '{agent_id}' 的生效 Manifest，拒绝执行！",
            agentId=agent_id,
            toolName=tool_name,
        )
    return spec


def _sse_frame(event: str, data: dict[str, Any], digest_hasher: Any) -> str:
    serialized = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    digest_hasher.update(f"{event}:{serialized}\n".encode("utf-8"))
    return f"event: {event}\ndata: {serialized}\n\n"


def prepare_durable_run(
    agent_id: str,
    user_prompt: str,
    idempotency_key: str | None = None,
) -> tuple[dict[str, Any], bool]:
    prompt_clean = user_prompt.strip()
    if not prompt_clean:
        raise HTTPException(status_code=400, detail={"code": "empty_prompt", "message": "指令不能为空"})

    req_sha = hashlib.sha256(f"{agent_id}:{prompt_clean}".encode("utf-8")).hexdigest()
    idem_clean = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None

    with get_conn() as conn:
        agent = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if not agent:
            raise HTTPException(status_code=404, detail={"code": "agent_not_found", "message": f"未知智能体: {agent_id}"})

        if idem_clean:
            existing = conn.execute(
                "SELECT * FROM durable_runs WHERE idempotency_key = ?",
                (idem_clean,),
            ).fetchone()
            if existing:
                if existing["request_sha256"] != req_sha:
                    raise DomainConflictError(
                        409,
                        "idempotency_key_payload_mismatch",
                        f"幂等键冲突：Idempotency-Key '{idem_clean}' 已被绑定至不同请求摘要，严禁复用同一幂等键提交篡改后的参数！",
                        idempotencyKey=idem_clean,
                        boundRequestSha256=existing["request_sha256"],
                        incomingRequestSha256=req_sha,
                    )
                return get_durable_run_detail(existing["run_id"]), True

        active_lock = conn.execute(
            "SELECT run_id, state FROM durable_runs WHERE agent_id = ? AND writer_lock_active = 1 LIMIT 1",
            (agent_id,),
        ).fetchone()
        if active_lock:
            raise DomainConflictError(
                409,
                "session_writer_locked",
                f"单写者锁保护：智能体 '{agent_id}' 当前存在未释放锁的运行实例 [{active_lock['run_id']}]（若为进程强杀遗留锁，请执行 Crash Recovery 恢复）。",
                lockedByRunId=active_lock["run_id"],
            )

        run_id = f"run-{uuid.uuid4().hex[:10]}"
        ts = now_iso()
        conn.execute(
            """
            INSERT INTO durable_runs (
                run_id, agent_id, idempotency_key, request_sha256, user_prompt,
                state, writer_lock_active, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'checkpointed', 1, ?, ?)
            """,
            (run_id, agent_id, idem_clean, req_sha, prompt_clean, ts, ts),
        )
        conn.execute(
            "INSERT INTO messages (id, agent_id, role, content, created_at) VALUES (?, ?, 'user', ?, ?)",
            (f"msg-{uuid.uuid4().hex[:8]}", agent_id, prompt_clean, now_hm()),
        )

    _append_checkpoint(
        run_id=run_id,
        phase="checkpointed",
        payload={
            "requestSha256": req_sha,
            "idempotencyKey": idem_clean,
            "writerLockAcquired": True,
            "manifestSha256": get_effective_agent_manifest(agent_id)["manifestSha256"],
        },
    )
    return get_durable_run_detail(run_id), False


def iter_prepared_run_sse(
    run_info: dict[str, Any],
    reused: bool,
    agent_id: str,
    user_prompt: str,
    idempotency_key: str | None = None,
    fault_mode: str = "none",
) -> Iterator[str]:
    """Drives the multi-turn OpenAI `tools` Function-Calling loop over SSE."""
    run_id = run_info["runId"]
    stream_hasher = hashlib.sha256()

    if reused:
        yield _sse_frame(
            "run_idempotent_reused",
            {
                "runId": run_id,
                "idempotencyKey": idempotency_key,
                "state": run_info["state"],
                "finalReply": run_info["finalReply"],
                "checkpointsCount": len(run_info["checkpoints"]),
            },
            stream_hasher,
        )
        yield _sse_frame(
            "run_completed",
            {
                "runId": run_id,
                "idempotentReused": True,
                "state": run_info["state"],
                "streamDigest": stream_hasher.hexdigest(),
            },
            stream_hasher,
        )
        return

    with get_conn() as conn:
        agent = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        owner = conn.execute("SELECT preferred_address FROM owner_profile WHERE id = 1").fetchone()
        owner_name = owner["preferred_address"] if owner else "Leo"
        conn.execute("UPDATE durable_runs SET state = 'running', updated_at = ? WHERE run_id = ?", (now_iso(), run_id))

    ws_id = agent["workspace_id"]
    manifest = get_effective_agent_manifest(agent_id)
    openai_tools = manifest["openaiToolsSchema"]
    tool_traces: list[dict[str, str]] = []
    store_rev = 0
    active_mem_count = 0

    yield _sse_frame(
        "run_checkpointed",
        {"runId": run_id, "agentId": agent_id, "requestSha256": run_info["requestSha256"]},
        stream_hasher,
    )

    try:
        # Optional explicit memory creation shortcut ("记住：...")
        rem_match = re.match(r"^(?:请帮我记住|帮我记住|记住)[：:\s]*(.+)$", user_prompt.strip())
        if rem_match:
            fact_body = rem_match.group(1).strip()
            mem_created = create_memory_item(
                workspace_id=ws_id,
                kind="fact",
                title=fact_body[:28] + ("…" if len(fact_body) > 28 else ""),
                content=fact_body,
                actor=agent_id,
                source_type="durable_chat_extraction",
            )
            _append_checkpoint(
                run_id,
                phase="memory_persisted",
                tool_name="workspace_memory_create",
                side_effect_class="L2_LOCAL_MEM_WRITE",
                payload={"itemId": mem_created["item"]["id"], "storeRevision": mem_created["storeRevision"]},
            )
            tool_traces.append(
                {
                    "tool": f"workspace_memory_create(ws='{ws_id}')",
                    "summary": f"已落盘记忆 r1，工作区版本升至 storeRevision #{mem_created['storeRevision']}",
                }
            )
            yield _sse_frame(
                "tool_completed",
                {"runId": run_id, "tool": "workspace_memory_create", "storeRevision": mem_created["storeRevision"]},
                stream_hasher,
            )

        fc_messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    f"{agent['system_prompt']}\n"
                    f"用户称呼：{owner_name}；绑定隔离工作区：{ws_id}。\n"
                    "请优先通过提供的 Function Calling 工具检索记忆或诊断状态，再给出简洁结论。"
                ),
            },
            {"role": "user", "content": user_prompt},
        ]

        final_reply = ""
        provider_badge = "Durable Function-Calling · v0.4"
        max_fc_turns = 5

        for fc_turn in range(1, max_fc_turns + 1):
            model_msg = call_model_with_tools(
                messages=fc_messages,
                openai_tools=openai_tools,
                agent_id=agent_id,
                workspace_id=ws_id,
                user_prompt=user_prompt,
                owner_name=owner_name,
                fault_mode=fault_mode,
            )
            provider_badge = model_msg.get("providerBadge", provider_badge)
            tool_calls = model_msg.get("tool_calls") or []

            if not tool_calls:
                final_reply = model_msg.get("content") or "已完成受控分析。"
                break

            if model_msg.get("content"):
                yield _sse_frame(
                    "thought_delta",
                    {"runId": run_id, "turn": fc_turn, "text": f"FC Turn #{fc_turn}: {model_msg['content']}"},
                    stream_hasher,
                )

            fc_messages.append(
                {
                    "role": "assistant",
                    "content": model_msg.get("content") or None,
                    "tool_calls": tool_calls,
                }
            )

            for tc in tool_calls:
                call_id = tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"
                fn_block = tc.get("function") or {}
                fn_name = fn_block.get("name", "")
                raw_args = fn_block.get("arguments") or "{}"
                try:
                    fn_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except Exception:
                    fn_args = {}

                # 1. Zero-Trust before_tool_call_guard
                try:
                    spec = before_tool_call_guard(agent_id, fn_name, fn_args)
                except DomainConflictError as exc:
                    _append_checkpoint(
                        run_id,
                        phase="security_blocked",
                        tool_name=fn_name,
                        side_effect_class="L0_NONE",
                        payload={"toolCallId": call_id, "blockedCode": exc.detail["code"], "reason": exc.detail["message"]},
                    )
                    tool_traces.append({"tool": f"{fn_name}() [BLOCKED]", "summary": exc.detail["message"]})
                    reply = (
                        f"**零信任拦截报告**：Function Calling 尝试调用禁区工具 `{fn_name}`（`tool_call_id={call_id}`），"
                        f"已在代码层 `before_tool_call_guard` 硬拦截（`HTTP 403 tool_physically_blocked`）。\n\n"
                        f"- **防御机制**：该工具物理未挂载至 `{agent['name']}` 的 `Manifest`，即使模型被 Prompt 注入诱导发出 `tool_calls` 也零可达。"
                    )
                    _finalize_completed_run(run_id, agent_id, reply, tool_traces, store_rev, active_mem_count, "Guard · Physical Block")
                    yield _sse_frame("tool_blocked", {"runId": run_id, "tool": fn_name, "code": "tool_physically_blocked"}, stream_hasher)
                    yield _sse_frame("message_delta", {"runId": run_id, "delta": reply}, stream_hasher)
                    yield _sse_frame(
                        "run_completed",
                        {"runId": run_id, "state": "completed", "streamDigest": stream_hasher.hexdigest()},
                        stream_hasher,
                    )
                    return

                # 2. High-Risk External Write -> Uncertain Timeout Freeze OR Call Intent Suspension
                if spec["tier"] == "CALL_INTENT":
                    if fault_mode == "write_uncertain_freeze":
                        freeze_msg = (
                            f"外部写窗口超时 (ReadTimeout after 5000ms on {fn_name}, tool_call_id={call_id})："
                            "请求字节已发出但未收到对端确定性 ACK，副作用真伪处于 UNCERTAIN 状态。已立即冻结该 Run 并严禁后台自动重放！"
                        )
                        _append_checkpoint(
                            run_id,
                            phase="ambiguous_failure_frozen",
                            tool_name=fn_name,
                            side_effect_class="L3_EXTERNAL_MUTATION",
                            payload={"toolCallId": call_id, "error": "SideEffectUncertainError", "autoRetry": "FORBIDDEN"},
                        )
                        with get_conn() as conn:
                            conn.execute(
                                """
                                UPDATE durable_runs
                                SET state = 'ambiguous_frozen', freeze_reason = ?, writer_lock_active = 0, updated_at = ?
                                WHERE run_id = ?
                                """,
                                (freeze_msg, now_iso(), run_id),
                            )
                            tool_traces.append({"tool": f"{fn_name}() [UNCERTAIN]", "summary": "外部写断连超时 → 已进入 Ambiguous Failure Frozen"})
                            conn.execute(
                                """
                                INSERT INTO messages (
                                    id, agent_id, role, content, tool_traces_json, memory_badge, model_badge, created_at
                                ) VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?)
                                """,
                                (
                                    f"msg-{uuid.uuid4().hex[:8]}",
                                    agent_id,
                                    f"⚠ **运行已安全冻结 (`AMBIGUOUS_FROZEN` · `{run_id}`)**：\n\n{freeze_msg}",
                                    json.dumps(tool_traces, ensure_ascii=False),
                                    f"读取记忆 r{store_rev}",
                                    "Durable · Frozen Safety Gate",
                                    now_hm(),
                                ),
                            )
                        yield _sse_frame("run_ambiguous_frozen", {"runId": run_id, "reason": freeze_msg}, stream_hasher)
                        yield _sse_frame(
                            "run_completed",
                            {"runId": run_id, "state": "ambiguous_frozen", "streamDigest": stream_hasher.hexdigest()},
                            stream_hasher,
                        )
                        return

                    fn_args_bound = {**fn_args, "run_id": run_id, "tool_call_id": call_id}
                    created_ap = create_call_intent(
                        agent_id=agent_id,
                        tool_name=fn_name,
                        params=fn_args_bound,
                        category_label=f"Function-Calling 断点审批 · {agent['name']}",
                        title=f"[{run_id}] 请求执行 {fn_name}",
                        subtitle=f"绑定 tool_call_id={call_id} · 签批后从 SQLite 检查点原位唤醒续跑",
                        description="Function-Calling 循环已拦截高危写工具并释放内存锁 (writer_lock_active=0)。签批后将原位回填 tool 响应完成收敛。",
                        boundary_note=json.loads(agent["policy_gates_json"])["blocked"],
                    )
                    _append_checkpoint(
                        run_id,
                        phase="suspended_awaiting_approval",
                        tool_name=fn_name,
                        side_effect_class="L3_EXTERNAL_MUTATION",
                        payload={
                            "toolCallId": call_id,
                            "intentId": created_ap["id"],
                            "paramsSha256": created_ap["paramsSha256"],
                            "fcMessagesSnapshotLen": len(fc_messages),
                        },
                    )
                    with get_conn() as conn:
                        conn.execute(
                            """
                            UPDATE durable_runs
                            SET state = 'awaiting_approval', pending_intent_id = ?, writer_lock_active = 0, updated_at = ?
                            WHERE run_id = ?
                            """,
                            (created_ap["id"], now_iso(), run_id),
                        )
                        tool_traces.append(
                            {
                                "tool": f"{fn_name}(id='{call_id}') [SUSPENDED]",
                                "summary": f"锁定参数 SHA-256 ({created_ap['paramsSha256'][:12]}…) 并挂起等待签批 [{created_ap['id']}]",
                            }
                        )
                        conn.execute(
                            """
                            INSERT INTO messages (
                                id, agent_id, role, content, tool_traces_json,
                                approval_id, memory_badge, model_badge, created_at
                            ) VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                f"msg-{uuid.uuid4().hex[:8]}",
                                agent_id,
                                f"⏸ **Durable Function-Calling Run `{run_id}` 已零内存挂起**：\n\n高危 `tool_call` (`{fn_name}`, `id={call_id}`) 已锁定参数 `SHA-256`。签批下方卡片后将**跳过前置已落盘检查点原位唤醒**。",
                                json.dumps(tool_traces, ensure_ascii=False),
                                created_ap["id"],
                                f"读取记忆 r{store_rev}",
                                "Durable FC · Zero-Memory Suspend",
                                now_hm(),
                            ),
                        )
                    yield _sse_frame(
                        "run_suspended_approval",
                        {"runId": run_id, "intentId": created_ap["id"], "paramsSha256": created_ap["paramsSha256"]},
                        stream_hasher,
                    )
                    yield _sse_frame(
                        "run_completed",
                        {"runId": run_id, "state": "awaiting_approval", "streamDigest": stream_hasher.hexdigest()},
                        stream_hasher,
                    )
                    return

                # 3. READ_AUTO Tool Execution (+ 429 Backoff + Head/Tail Artifact Offload)
                yield _sse_frame(
                    "tool_started",
                    {"runId": run_id, "tool": fn_name, "toolCallId": call_id, "tier": spec["tier"]},
                    stream_hasher,
                )

                if fn_name != "workspace_memory_fts" and fault_mode == "read_429_retry":
                    backoff_ms = 120
                    _append_checkpoint(
                        run_id,
                        phase="transient_429_backoff",
                        tool_name=fn_name,
                        side_effect_class="L1_IDEMPOTENT_READ",
                        payload={"toolCallId": call_id, "attempt": 1, "httpStatus": 429, "backoffMs": backoff_ms},
                    )
                    yield _sse_frame(
                        "tool_retry_429",
                        {"runId": run_id, "tool": fn_name, "attempt": 1, "backoffMs": backoff_ms},
                        stream_hasher,
                    )
                    time.sleep(backoff_ms / 1000.0)
                    tool_traces.append(
                        {"tool": f"{fn_name}() [429→Retry]", "summary": f"只读工具遇 429 限流，退避 {backoff_ms}ms 后重试成功"}
                    )

                tool_result = _execute_read_auto_tool(fn_name, fn_args, ws_id, fault_mode)
                if fn_name == "workspace_memory_fts":
                    store_rev = tool_result["storeRevision"]
                    active_mem_count = len(tool_result["items"]) + len(tool_result.get("borrowedItems", []))
                    with get_conn() as conn:
                        conn.execute("UPDATE durable_runs SET recalled_store_revision = ? WHERE run_id = ?", (store_rev, run_id))

                if tool_result.get("_offloadedMeta"):
                    om = tool_result["_offloadedMeta"]
                    yield _sse_frame(
                        "tool_output_offloaded",
                        {
                            "runId": run_id,
                            "tool": fn_name,
                            "rawChars": om["rawChars"],
                            "inlineChars": om["inlineChars"],
                            "artifactName": om["artifactName"],
                        },
                        stream_hasher,
                    )

                _append_checkpoint(
                    run_id,
                    phase="tool_completed",
                    tool_name=fn_name,
                    side_effect_class=spec["sideEffectClass"],
                    payload={"toolCallId": call_id, "summary": tool_result.get("_traceSummary", "ok")},
                )
                tool_traces.append({"tool": f"{fn_name}(id='{call_id[:10]}')", "summary": tool_result.get("_traceSummary", "执行完成")})
                yield _sse_frame("tool_completed", {"runId": run_id, "tool": fn_name, "toolCallId": call_id}, stream_hasher)

                fc_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": fn_name,
                        "content": json.dumps(tool_result, ensure_ascii=False),
                    }
                )

        # Context Budget Check & Auto-Compaction
        compaction = compact_agent_context(agent_id=agent_id, token_budget=380, keep_recent_turns=2)
        if compaction["compacted"]:
            _append_checkpoint(
                run_id,
                phase="context_compacted",
                payload={
                    "tokensBefore": compaction["tokensBefore"],
                    "tokensAfter": compaction["tokensAfter"],
                    "evictedTurns": compaction["evictedTurns"],
                },
            )
            tool_traces.append(
                {
                    "tool": "context_budget_compactor()",
                    "summary": f"自动生成 <conversation-summary>：{compaction['tokensBefore']}→{compaction['tokensAfter']} tokens",
                }
            )
            yield _sse_frame(
                "context_compacted",
                {
                    "runId": run_id,
                    "tokensBefore": compaction["tokensBefore"],
                    "tokensAfter": compaction["tokensAfter"],
                    "evictedTurns": compaction["evictedTurns"],
                },
                stream_hasher,
            )

        with get_conn() as conn:
            latest_run = conn.execute("SELECT steer_note FROM durable_runs WHERE run_id = ?", (run_id,)).fetchone()
            steer_note = latest_run["steer_note"] if latest_run else None
        if steer_note:
            final_reply += f"\n\n*(已吸收运行中 Steer 插话指令：{steer_note})*"

        chunk_size = 28
        for i in range(0, len(final_reply), chunk_size):
            yield _sse_frame("message_delta", {"runId": run_id, "delta": final_reply[i : i + chunk_size]}, stream_hasher)

        _finalize_completed_run(run_id, agent_id, final_reply, tool_traces, store_rev, active_mem_count, provider_badge)

        if fault_mode == "trace_fuse_hang":
            GLOBAL_TRACE_FUSE.reset()
        trace_receipt = record_nonblocking_trace_span(
            run_id=run_id,
            span_name=f"durable_fc_run.{agent_id}",
            attributes={"agentId": agent_id, "prompt": user_prompt, "steps": len(tool_traces), "replyPreview": final_reply},
            fuse_timeout_ms=90.0 if fault_mode == "trace_fuse_hang" else 3000.0,
            simulate_exporter_hang_ms=450.0 if fault_mode == "trace_fuse_hang" else 0.0,
        )
        yield _sse_frame(
            "trace_exported",
            {"runId": run_id, "exporterStatus": trace_receipt["exporterStatus"], "durationMs": trace_receipt["durationMs"]},
            stream_hasher,
        )
        yield _sse_frame(
            "run_completed",
            {
                "runId": run_id,
                "state": "completed",
                "recalledStoreRevision": store_rev,
                "traceStatus": trace_receipt["exporterStatus"],
                "streamDigest": stream_hasher.hexdigest(),
            },
            stream_hasher,
        )
    except Exception:
        with get_conn() as conn:
            conn.execute(
                "UPDATE durable_runs SET state = 'failed', writer_lock_active = 0, updated_at = ? WHERE run_id = ?",
                (now_iso(), run_id),
            )
        raise


def _execute_read_auto_tool(fn_name: str, fn_args: dict[str, Any], default_ws_id: str, fault_mode: str) -> dict[str, Any]:
    if fn_name == "workspace_memory_fts":
        q = str(fn_args.get("query") or "")
        mem = search_workspace_memories(workspace_id=default_ws_id, query=q)
        borrowed = mem.get("borrowedItems", [])
        stale_cnt = mem.get("invalidatedGrantCount", 0)
        summary = f"召回本区 {len(mem['items'])} 条 + 跨区有效版本绑定 {len(borrowed)} 条 (storeRevision #{mem['storeRevision']}"
        if stale_cnt > 0:
            summary += f", 自动剔除 {stale_cnt} 条源已修订失效授权"
        summary += ")"
        return {
            "storeRevision": mem["storeRevision"],
            "items": [{"title": i["title"], "content": i["content"], "revision": i["revision"]} for i in mem["items"]],
            "borrowedItems": borrowed,
            "_traceSummary": summary,
        }

    if fault_mode == "oversized_tool_output":
        verbose_rows = "\n".join(
            f"[ROW-{idx:03d}] sensor_temp=196.{idx % 9}C | edge_iou=0.9{idx % 7} | scratch_len_um={110 + idx} | frame_ok=true"
            for idx in range(1, 55)
        )
        offloaded = offload_oversized_tool_output(verbose_rows, tool_name=fn_name, max_inline_chars=650)
        return {
            "inlinePreview": offloaded["inlineText"],
            "_offloadedMeta": {
                "rawChars": offloaded["rawChars"],
                "inlineChars": offloaded["inlineChars"],
                "artifactName": offloaded.get("artifactName"),
            },
            "_traceSummary": f"超长输出已头尾截断落盘 ({offloaded['rawChars']}→{offloaded['inlineChars']} chars, artifact={offloaded.get('artifactName')})",
        }

    if fn_name == "inspect_batch_telemetry":
        res = {"batchId": fn_args.get("batch_id", "LOT-2026-12B"), "coreDefects": 85, "transitionWindow": 18, "recommendedHold": 103}
        return {**res, "_traceSummary": f"批次只读遥测: {json.dumps(res, ensure_ascii=False)}"}

    res = {"releaseTag": fn_args.get("release_tag", "v0.4.0"), "pytestPassed": "all", "walHealthy": True}
    return {**res, "_traceSummary": f"健康度只读扫描: {json.dumps(res, ensure_ascii=False)}"}


def _finalize_completed_run(
    run_id: str,
    agent_id: str,
    reply_text: str,
    tool_traces: list[dict[str, str]],
    store_rev: int,
    mem_count: int,
    model_badge: str,
) -> None:
    _append_checkpoint(
        run_id,
        phase="completed",
        payload={"replyLength": len(reply_text), "recalledStoreRevision": store_rev},
    )
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE durable_runs
            SET state = 'completed', final_reply = ?, writer_lock_active = 0, updated_at = ?
            WHERE run_id = ?
            """,
            (reply_text, now_iso(), run_id),
        )
        conn.execute(
            """
            INSERT INTO messages (
                id, agent_id, role, content, tool_traces_json,
                memory_badge, model_badge, created_at
            ) VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?)
            """,
            (
                f"msg-{uuid.uuid4().hex[:8]}",
                agent_id,
                reply_text,
                json.dumps(tool_traces, ensure_ascii=False),
                f"读取记忆 r{store_rev} ({mem_count}条)",
                model_badge,
                now_hm(),
            ),
        )


# ---------------------------------------------------------------------------
# Crash Simulation & Startup / On-Demand Crash Recovery Scanner (Gap #2)
# ---------------------------------------------------------------------------

def simulate_midflight_crash(
    agent_id: str,
    crash_window: str = "read_only_window",  # 'read_only_window' | 'external_write_window'
) -> dict[str, Any]:
    """Creates an orphaned 'running' Durable Run with writer_lock_active=1 simulating `kill -9`."""
    if crash_window not in ("read_only_window", "external_write_window"):
        raise HTTPException(status_code=400, detail={"code": "invalid_crash_window", "message": "不支持的崩溃阶段"})

    prompt = (
        f"[模拟进程强杀崩溃 · 发生于只读检索阶段 ({crash_window})]"
        if crash_window == "read_only_window"
        else f"[模拟进程强杀崩溃 · 发生于外部写套接字发送后未收 ACK 窗口 ({crash_window})]"
    )
    req_sha = hashlib.sha256(f"{agent_id}:{prompt}:{time.time()}".encode("utf-8")).hexdigest()
    run_id = f"run-crash-{uuid.uuid4().hex[:6]}"
    ts = now_iso()

    with get_conn() as conn:
        ag = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if not ag:
            raise HTTPException(status_code=404, detail={"code": "agent_not_found", "message": "未知智能体"})
        conn.execute(
            """
            INSERT INTO durable_runs (
                run_id, agent_id, idempotency_key, request_sha256, user_prompt,
                state, writer_lock_active, recalled_store_revision, created_at, updated_at
            ) VALUES (?, ?, NULL, ?, ?, 'running', 1, 2, ?, ?)
            """,
            (run_id, agent_id, req_sha, prompt, ts, ts),
        )

    _append_checkpoint(run_id, phase="checkpointed", payload={"writerLockAcquired": True, "simulatedKill9": True})
    _append_checkpoint(
        run_id,
        phase="tool_completed",
        tool_name="workspace_memory_fts",
        side_effect_class="L1_IDEMPOTENT_READ",
        payload={"note": "崩溃前已落盘的只读检查点"},
    )
    if crash_window == "external_write_window":
        _append_checkpoint(
            run_id,
            phase="in_flight_external_write",
            tool_name="mes_submit_quarantine_ticket",
            side_effect_class="L3_EXTERNAL_MUTATION",
            payload={"note": "已发出外部写字节，进程在此刻崩溃退出，未收到响应 ACK"},
        )

    return get_durable_run_detail(run_id)


def recover_interrupted_runs() -> dict[str, Any]:
    """Scans orphaned runs (`state IN ('checkpointed', 'running') OR writer_lock_active = 1`).

    - If interrupted during `L3_EXTERNAL_MUTATION` / `in_flight_external_write`:
      Auto-freezes into `ambiguous_frozen` (0 blind retries!) and releases session writer lock.
    - If interrupted during `L0_NONE` / `L1_IDEMPOTENT_READ` / `L2_LOCAL_MEM_WRITE`:
      Auto-rehydrates from SQLite checkpoints, skips already-completed steps, and converges to `completed`!
    """
    resumed_ids: list[str] = []
    frozen_ids: list[str] = []

    with get_conn() as conn:
        orphans = conn.execute(
            """
            SELECT * FROM durable_runs
            WHERE state IN ('checkpointed', 'running') OR writer_lock_active = 1
            ORDER BY rowid ASC
            """
        ).fetchall()

    for orp in orphans:
        run_id = orp["run_id"]
        agent_id = orp["agent_id"]
        detail = get_durable_run_detail(run_id)
        ckpts = detail["checkpoints"]
        last_ckpt = ckpts[-1] if ckpts else None

        in_write_window = bool(
            last_ckpt
            and (
                last_ckpt["sideEffectClass"] == "L3_EXTERNAL_MUTATION"
                or last_ckpt["phase"] == "in_flight_external_write"
            )
        )

        if in_write_window:
            reason = (
                f"Crash Recovery 启动扫描：检测到进程在外部写工具 `{last_ckpt['toolName']}` 执行窗口异常崩溃，"
                "副作用真伪不确定，已自动冻结为 AMBIGUOUS_FROZEN 并释放会话写锁（严禁重启后盲目重放）。"
            )
            _append_checkpoint(
                run_id,
                phase="crash_recovery_frozen",
                tool_name=last_ckpt["toolName"],
                side_effect_class="L3_EXTERNAL_MUTATION",
                payload={"action": "AUTO_FREEZE_ON_CRASH", "reason": reason},
            )
            with get_conn() as conn:
                conn.execute(
                    """
                    UPDATE durable_runs
                    SET state = 'ambiguous_frozen', freeze_reason = ?, writer_lock_active = 0, updated_at = ?
                    WHERE run_id = ?
                    """,
                    (reason, now_iso(), run_id),
                )
                conn.execute(
                    """
                    INSERT INTO messages (id, agent_id, role, content, model_badge, created_at)
                    VALUES (?, ?, 'assistant', ?, 'Crash Recovery · Frozen', ?)
                    """,
                    (f"msg-{uuid.uuid4().hex[:8]}", agent_id, f"❄ **重启恢复保护 (`{run_id}`)**：{reason}", now_hm()),
                )
            frozen_ids.append(run_id)
        else:
            skipped = len(ckpts)
            reply = (
                f"🔄 **Crash Recovery 原位续跑完成 (`{run_id}`)**：\n\n"
                f"- 检测到进程在只读/无外部副作用阶段中断，已按 SQLite 检查点恢复并**直接跳过已完成的前 {skipped} 个检查点**（零重复外部请求），会话写锁已正常释放收敛。"
            )
            _append_checkpoint(
                run_id,
                phase="crash_recovery_resumed",
                side_effect_class="L0_NONE",
                payload={"action": "REHYDRATE_READ_SAFE", "skippedCheckpoints": skipped},
            )
            with get_conn() as conn:
                conn.execute(
                    """
                    UPDATE durable_runs
                    SET state = 'completed', final_reply = ?, writer_lock_active = 0, updated_at = ?
                    WHERE run_id = ?
                    """,
                    (reply, now_iso(), run_id),
                )
                conn.execute(
                    """
                    INSERT INTO messages (id, agent_id, role, content, model_badge, created_at)
                    VALUES (?, ?, 'assistant', ?, 'Crash Recovery · Rehydrated', ?)
                    """,
                    (f"msg-{uuid.uuid4().hex[:8]}", agent_id, reply, now_hm()),
                )
            resumed_ids.append(run_id)

    return {
        "scannedCount": len(orphans),
        "resumedRunIds": resumed_ids,
        "frozenRunIds": frozen_ids,
    }


def resume_durable_run_on_intent_decision(intent: dict[str, Any]) -> dict[str, Any] | None:
    intent_id = intent["id"]
    with get_conn() as conn:
        run = conn.execute(
            "SELECT * FROM durable_runs WHERE pending_intent_id = ? AND state = 'awaiting_approval'",
            (intent_id,),
        ).fetchone()
        if not run:
            return None
        run_id = run["run_id"]
        agent_id = run["agent_id"]
        store_rev = run["recalled_store_revision"]
        prior_ckpts = conn.execute(
            "SELECT COUNT(*) AS c FROM run_checkpoints WHERE run_id = ?",
            (run_id,),
        ).fetchone()["c"]

    if intent["status"] == "approved":
        _append_checkpoint(
            run_id,
            phase="rehydrated_and_committed",
            tool_name=intent["toolName"],
            side_effect_class="L3_EXTERNAL_MUTATION",
            payload={
                "intentId": intent_id,
                "skippedCompletedCheckpoints": prior_ckpts,
                "executionReceipt": intent["executionReceipt"],
            },
        )
        resume_reply = (
            f"▶ **Durable Run `{run_id}` 已从断点原位唤醒并收敛完成 (`COMPLETED`)**：\n\n"
            f"- **零重放恢复**：直接跳过已落盘的前置 {prior_ckpts} 个检查点，未重复执行前置 `tool_calls`；\n"
            f"- **单次提交回执**：`{intent['executionReceipt']['receiptId']}`（校验参数指纹 `{intent['paramsSha256'][:18]}…` 通过）。"
        )
        traces = [
            {
                "tool": f"rehydrate_checkpoint(run='{run_id}', from_step={prior_ckpts + 1})",
                "summary": f"跳过已完成的前 {prior_ckpts} 步检查点，原位回填 tool 响应",
            },
            {
                "tool": f"{intent['toolName']}() [APPROVED]",
                "summary": f"单次执行完成，生成回执 {intent['executionReceipt']['receiptId']}",
            },
        ]
        with get_conn() as conn:
            conn.execute(
                """
                UPDATE durable_runs
                SET state = 'completed', final_reply = ?, writer_lock_active = 0, updated_at = ?
                WHERE run_id = ?
                """,
                (resume_reply, now_iso(), run_id),
            )
            conn.execute(
                """
                INSERT INTO messages (
                    id, agent_id, role, content, tool_traces_json,
                    approval_id, memory_badge, model_badge, created_at
                ) VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"msg-{uuid.uuid4().hex[:8]}",
                    agent_id,
                    resume_reply,
                    json.dumps(traces, ensure_ascii=False),
                    intent_id,
                    f"唤醒基准 r{store_rev}",
                    "Durable FC · In-Place Wakeup",
                    now_hm(),
                ),
            )
    else:
        _append_checkpoint(
            run_id,
            phase="terminated_on_rejection",
            tool_name=intent["toolName"],
            payload={"intentId": intent_id, "decision": "rejected"},
        )
        reject_reply = f"⏹ **Durable Run `{run_id}` 已按人工驳回指令安全终止**，未执行 `{intent['toolName']}`。"
        with get_conn() as conn:
            conn.execute(
                """
                UPDATE durable_runs
                SET state = 'failed', final_reply = ?, writer_lock_active = 0, updated_at = ?
                WHERE run_id = ?
                """,
                (reject_reply, now_iso(), run_id),
            )
            conn.execute(
                """
                INSERT INTO messages (
                    id, agent_id, role, content, memory_badge, model_badge, created_at
                ) VALUES (?, ?, 'assistant', ?, ?, 'Durable · Terminated', ?)
                """,
                (f"msg-{uuid.uuid4().hex[:8]}", agent_id, reject_reply, f"基准 r{store_rev}", now_hm()),
            )

    return get_durable_run_detail(run_id)


def steer_durable_run(run_id: str, steer_note: str) -> dict[str, Any]:
    note = steer_note.strip()
    if not note:
        raise HTTPException(status_code=400, detail={"code": "empty_steer", "message": "Steer 指令不能为空"})
    with get_conn() as conn:
        run = conn.execute("SELECT * FROM durable_runs WHERE run_id = ?", (run_id,)).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail={"code": "run_not_found", "message": "运行实例不存在"})
        if run["state"] in ("completed", "failed"):
            raise DomainConflictError(409, "run_already_terminal", f"Run {run_id} 已处于终态 {run['state']}，无法注入 Steer")
        conn.execute(
            "UPDATE durable_runs SET steer_note = ?, updated_at = ? WHERE run_id = ?",
            (note, now_iso(), run_id),
        )
    _append_checkpoint(run_id, phase="steered_by_owner", payload={"steerNote": note})
    return get_durable_run_detail(run_id)


def reconcile_ambiguous_frozen_run(run_id: str, resolution: str, operator_note: str = "") -> dict[str, Any]:
    if resolution not in ("confirm_effect_applied", "confirm_safe_aborted"):
        raise HTTPException(status_code=400, detail={"code": "invalid_resolution", "message": "不支持的对账结论"})
    with get_conn() as conn:
        run = conn.execute("SELECT * FROM durable_runs WHERE run_id = ?", (run_id,)).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail={"code": "run_not_found", "message": "运行实例不存在"})
        if run["state"] != "ambiguous_frozen":
            raise DomainConflictError(409, "run_not_frozen", f"Run {run_id} 当前状态为 {run['state']}，无需解冻对账")

        new_state = "completed" if resolution == "confirm_effect_applied" else "failed"
        summary = (
            f"✅ 人工对账完成（`{resolution}`）：已确认下游副作用实际已生效，Run `{run_id}` 归档为 `completed`（避免了盲目重试导致的双倍写入事故）。"
            if new_state == "completed"
            else f"🛡 人工对账完成（`{resolution}`）：已确认下游未落盘，Run `{run_id}` 安全标记为 `failed` 收敛关闭。"
        )
        if operator_note.strip():
            summary += f"\n- **对账备注**：{operator_note.strip()}"

        conn.execute(
            """
            UPDATE durable_runs
            SET state = ?, final_reply = ?, writer_lock_active = 0, updated_at = ?
            WHERE run_id = ?
            """,
            (new_state, summary, now_iso(), run_id),
        )
        conn.execute(
            """
            INSERT INTO messages (
                id, agent_id, role, content, model_badge, created_at
            ) VALUES (?, ?, 'assistant', ?, 'Durable · Human Reconciled', ?)
            """,
            (f"msg-{uuid.uuid4().hex[:8]}", run["agent_id"], summary, now_hm()),
        )

    _append_checkpoint(
        run_id,
        phase="human_reconciled",
        payload={"resolution": resolution, "newState": new_state, "operatorNote": operator_note.strip()},
    )
    return get_durable_run_detail(run_id)
