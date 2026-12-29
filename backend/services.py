"""Core domain services & state machines for DotTeam Workbench.

1. Workspace Memory v2:
   - Physical workspace isolation (workspace_id)
   - SQLite FTS5 full-text search + CJK substring recall
   - Atomic Compare-And-Swap (CAS) on expected_revision -> HTTP 409 revision_conflict
   - Tombstone soft-delete preserving audit version history
2. Call Intent Parameter-Bound Approval:
   - Canonical JSON SHA-256 parameter locking
   - Digest mismatch detection (HTTP 409 parameter_digest_mismatch)
   - Single-execution idempotency guard (HTTP 409 intent_already_decided)
3. Multi-Agent Controlled Group Handoff:
   - Pending approval slot yielding (HTTP 409 group_awaiting_approval)
   - Step budget cap enforcement (HTTP 429 handoff_budget_exhausted)
   - Adversarial Dual-Audit (Business Specialist + Zero-Write QA Auditor -> Call Intent)
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from typing import Any

import httpx
from fastapi import HTTPException

from .db import canonical_params_sha256, get_conn, now_hm, now_iso


class DomainConflictError(HTTPException):
    def __init__(self, status_code: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(
            status_code=status_code,
            detail={"code": code, "message": message, **extra},
        )


def _format_memory_item(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    versions = conn.execute(
        """
        SELECT revision, change_type, title, content, actor, created_at
        FROM memory_versions
        WHERE item_id = ?
        ORDER BY revision DESC, id DESC
        """,
        (row["id"],),
    ).fetchall()
    return {
        "id": row["id"],
        "workspaceId": row["workspace_id"],
        "kind": row["kind"],
        "title": row["title"],
        "content": row["content"],
        "canonicalKey": row["canonical_key"],
        "status": row["status"],
        "revision": row["revision"],
        "updatedAt": row["updated_at"],
        "provenance": json.loads(row["provenance_json"]),
        "versions": [
            {
                "revision": v["revision"],
                "changeType": v["change_type"],
                "title": v["title"],
                "content": v["content"],
                "actor": v["actor"],
                "createdAt": v["created_at"],
            }
            for v in versions
        ],
    }


def _format_intent(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "agentId": row["agent_id"],
        "groupId": row["group_id"],
        "categoryLabel": row["category_label"],
        "title": row["title"],
        "subtitle": row["subtitle"],
        "description": row["description"],
        "boundaryNote": row["boundary_note"],
        "toolName": row["tool_name"],
        "params": json.loads(row["params_json"]),
        "paramsText": row["params_json"],
        "paramsSha256": row["params_sha256"],
        "auditorVerdict": row["auditor_verdict"],
        "status": row["status"],
        "executionReceipt": json.loads(row["execution_receipt_json"]) if row["execution_receipt_json"] else None,
        "createdAt": row["created_at"],
        "decidedAt": row["decided_at"],
    }


def get_bootstrap_state() -> dict[str, Any]:
    with get_conn() as conn:
        owner = conn.execute("SELECT * FROM owner_profile WHERE id = 1").fetchone()
        workspaces_rows = conn.execute("SELECT * FROM workspaces ORDER BY workspace_id").fetchall()
        agents_rows = conn.execute("SELECT * FROM agents ORDER BY is_default DESC, id ASC").fetchall()
        intents_rows = conn.execute("SELECT * FROM call_intents ORDER BY created_at DESC, id DESC").fetchall()
        groups_rows = conn.execute("SELECT * FROM chat_groups ORDER BY id ASC").fetchall()

        pending_by_agent: dict[str, int] = {}
        for ir in intents_rows:
            if ir["status"] == "pending":
                pending_by_agent[ir["agent_id"]] = pending_by_agent.get(ir["agent_id"], 0) + 1

        agents = []
        conversations: dict[str, list[dict[str, Any]]] = {}
        for ar in agents_rows:
            aid = ar["id"]
            agents.append(
                {
                    "id": aid,
                    "name": ar["name"],
                    "roleLabel": ar["role_label"],
                    "shape": ar["shape"],
                    "color": ar["color"],
                    "isDefault": bool(ar["is_default"]),
                    "status": "attention" if pending_by_agent.get(aid, 0) > 0 else "idle",
                    "pendingCount": pending_by_agent.get(aid, 0),
                    "modelLabel": ar["model_label"],
                    "workspaceId": ar["workspace_id"],
                    "executionMode": ar["execution_mode"],
                    "skills": json.loads(ar["skills_json"]),
                    "mcps": json.loads(ar["mcps_json"]),
                    "policyGates": json.loads(ar["policy_gates_json"]),
                    "description": ar["description"],
                    "quickPrompts": json.loads(ar["quick_prompts_json"]),
                    "systemPrompt": ar["system_prompt"],
                }
            )
            msg_rows = conn.execute(
                "SELECT * FROM messages WHERE agent_id = ? ORDER BY rowid ASC",
                (aid,),
            ).fetchall()
            conversations[aid] = [
                {
                    "id": m["id"],
                    "role": m["role"],
                    "content": m["content"],
                    "toolTraces": json.loads(m["tool_traces_json"]),
                    "approvalId": m["approval_id"],
                    "memoryBadge": m["memory_badge"],
                    "modelBadge": m["model_badge"],
                    "time": m["created_at"],
                }
                for m in msg_rows
            ]

        workspaces: dict[str, dict[str, Any]] = {}
        for wr in workspaces_rows:
            ws_id = wr["workspace_id"]
            item_rows = conn.execute(
                """
                SELECT * FROM memory_items
                WHERE workspace_id = ? AND status = 'active'
                ORDER BY rowid DESC
                """,
                (ws_id,),
            ).fetchall()
            deleted_count = conn.execute(
                "SELECT COUNT(*) AS c FROM memory_items WHERE workspace_id = ? AND status = 'deleted'",
                (ws_id,),
            ).fetchone()["c"]
            workspaces[ws_id] = {
                "workspaceId": ws_id,
                "label": wr["label"],
                "storeRevision": wr["store_revision"],
                "tombstoneCount": deleted_count,
                "items": [_format_memory_item(conn, ir) for ir in item_rows],
            }

        groups = []
        for gr in groups_rows:
            gid = gr["id"]
            evs = conn.execute(
                "SELECT event_text FROM group_events WHERE group_id = ? ORDER BY id ASC",
                (gid,),
            ).fetchall()
            gms = conn.execute(
                "SELECT * FROM group_messages WHERE group_id = ? ORDER BY rowid ASC",
                (gid,),
            ).fetchall()
            blocking_intent = conn.execute(
                "SELECT id FROM call_intents WHERE group_id = ? AND status = 'pending' LIMIT 1",
                (gid,),
            ).fetchone()
            groups.append(
                {
                    "id": gid,
                    "name": gr["name"],
                    "description": gr["description"],
                    "memberIds": json.loads(gr["member_ids_json"]),
                    "usedBudget": gr["used_budget"],
                    "maxBudget": gr["max_budget"],
                    "awaitingApprovalId": blocking_intent["id"] if blocking_intent else None,
                    "events": [e["event_text"] for e in evs],
                    "messages": [
                        {
                            "id": gm["id"],
                            "authorKind": gm["author_kind"],
                            "agentId": gm["agent_id"],
                            "handoffTag": gm["handoff_tag"],
                            "content": gm["content"],
                            "mentions": json.loads(gm["mentions_json"]),
                            "approvalId": gm["approval_id"],
                            "modelBadge": gm["model_badge"],
                            "time": gm["created_at"],
                        }
                        for gm in gms
                    ],
                }
            )

        from .context_engine import list_context_compactions
        from .durable_runtime import get_effective_agent_manifest, list_durable_runs
        from .evals_runner import list_eval_runs
        from .llm_provider import RUNTIME_LLM_CONFIG
        from .observability import list_trace_spans

        for ag_item in agents:
            ag_item["toolManifest"] = get_effective_agent_manifest(ag_item["id"])

        goals_data, routines_data = _query_goals_and_routines(conn)
        cross_grants = _query_cross_grants(conn)

        return {
            "ownerProfile": {
                "preferredAddress": owner["preferred_address"],
                "followUpMode": owner["follow_up_mode"],
                "theme": owner["theme"],
            },
            "runtimeMode": RUNTIME_LLM_CONFIG.public_status(),
            "agents": agents,
            "conversations": conversations,
            "workspaces": workspaces,
            "crossGrants": cross_grants,
            "approvals": [_format_intent(ir) for ir in intents_rows],
            "groups": groups,
            "goals": goals_data,
            "routines": routines_data,
            "durableRuns": list_durable_runs(limit=30),
            "contextCompactions": list_context_compactions(limit=15),
            "traceSpans": list_trace_spans(limit=25),
            "evalRuns": list_eval_runs(limit=10),
        }


# ---------------------------------------------------------------------------
# Engine 1: Workspace Memory v2 (FTS5 + CAS 409 + Tombstone)
# ---------------------------------------------------------------------------

def _build_fts_query(raw_q: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+", raw_q.strip())
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"*' for t in tokens)


def search_workspace_memories(
    workspace_id: str,
    query: str = "",
    kind: str = "all",
    include_deleted: bool = False,
) -> dict[str, Any]:
    with get_conn() as conn:
        ws = conn.execute("SELECT * FROM workspaces WHERE workspace_id = ?", (workspace_id,)).fetchone()
        if not ws:
            raise HTTPException(status_code=404, detail={"code": "workspace_not_found", "message": f"未知工作区: {workspace_id}"})

        status_clause = "" if include_deleted else "AND m.status = 'active'"
        kind_clause = "" if kind in ("", "all") else "AND m.kind = ?"
        params: list[Any] = [workspace_id]
        if kind_clause:
            params.append(kind)

        q_clean = query.strip()
        search_engine = "scan"
        rows: list[sqlite3.Row] = []

        if q_clean:
            fts_expr = _build_fts_query(q_clean)
            matched_ids: list[str] = []
            if fts_expr:
                fts_rows = conn.execute(
                    """
                    SELECT item_id FROM memory_fts
                    WHERE workspace_id = ? AND memory_fts MATCH ?
                    ORDER BY rank
                    """,
                    (workspace_id, fts_expr),
                ).fetchall()
                matched_ids = [r["item_id"] for r in fts_rows]
                if matched_ids:
                    search_engine = "fts5"

            # Substring supplement for CJK mid-token substrings while keeping active/workspace isolation
            like_pat = f"%{q_clean}%"
            like_rows = conn.execute(
                f"""
                SELECT id FROM memory_items m
                WHERE m.workspace_id = ? {status_clause} {kind_clause}
                  AND (m.title LIKE ? OR m.content LIKE ? OR m.canonical_key LIKE ?)
                ORDER BY m.rowid DESC
                """,
                (*params, like_pat, like_pat, like_pat),
            ).fetchall()
            for lr in like_rows:
                if lr["id"] not in matched_ids:
                    matched_ids.append(lr["id"])
                    if search_engine == "scan":
                        search_engine = "fts5+cjk_substring"

            if matched_ids:
                placeholders = ",".join("?" for _ in matched_ids)
                item_rows = conn.execute(
                    f"""
                    SELECT * FROM memory_items m
                    WHERE m.workspace_id = ? {status_clause} {kind_clause}
                      AND m.id IN ({placeholders})
                    """,
                    (*params, *matched_ids),
                ).fetchall()
                by_id = {r["id"]: r for r in item_rows}
                rows = [by_id[mid] for mid in matched_ids if mid in by_id]
        else:
            rows = conn.execute(
                f"""
                SELECT * FROM memory_items m
                WHERE m.workspace_id = ? {status_clause} {kind_clause}
                ORDER BY m.rowid DESC
                """,
                tuple(params),
            ).fetchall()

        # Evaluate cross-workspace version-pinned grants targeting this workspace!
        grant_rows = conn.execute(
            """
            SELECT g.grant_id, g.source_workspace_id, g.source_item_id, g.pinned_revision,
                   m.title, m.content, m.kind, m.status AS current_status, m.revision AS current_revision
            FROM memory_cross_grants g
            JOIN memory_items m ON m.id = g.source_item_id
            WHERE g.target_workspace_id = ?
            ORDER BY g.rowid DESC
            """,
            (workspace_id,),
        ).fetchall()

        borrowed_valid: list[dict[str, Any]] = []
        invalidated_count = 0
        for gr in grant_rows:
            is_valid = gr["current_status"] == "active" and gr["current_revision"] == gr["pinned_revision"]
            if is_valid:
                if not q_clean or (q_clean.lower() in (gr["title"] + " " + gr["content"]).lower()):
                    borrowed_valid.append(
                        {
                            "grantId": gr["grant_id"],
                            "sourceWorkspaceId": gr["source_workspace_id"],
                            "sourceItemId": gr["source_item_id"],
                            "pinnedRevision": gr["pinned_revision"],
                            "kind": gr["kind"],
                            "title": gr["title"],
                            "content": gr["content"],
                        }
                    )
            else:
                invalidated_count += 1

        return {
            "workspaceId": workspace_id,
            "storeRevision": ws["store_revision"],
            "searchEngine": search_engine,
            "items": [_format_memory_item(conn, r) for r in rows],
            "borrowedItems": borrowed_valid,
            "invalidatedGrantCount": invalidated_count,
        }


def create_memory_item(
    workspace_id: str,
    kind: str,
    title: str,
    content: str,
    actor: str = "web_user",
    source_type: str = "manual_create",
) -> dict[str, Any]:
    if kind not in ("fact", "decision", "lesson", "open_loop"):
        raise HTTPException(status_code=400, detail={"code": "invalid_kind", "message": f"不支持的记忆类型: {kind}"})
    with get_conn() as conn:
        ws = conn.execute("SELECT * FROM workspaces WHERE workspace_id = ?", (workspace_id,)).fetchone()
        if not ws:
            raise HTTPException(status_code=404, detail={"code": "workspace_not_found", "message": f"未知工作区: {workspace_id}"})

        item_id = f"mem-{uuid.uuid4().hex[:8]}"
        ts = now_hm()
        ckey = f"custom.{kind}.{int(time.time() * 1000)}"
        prov = {"sourceType": source_type, "actor": actor, "observedAt": now_iso()}

        conn.execute(
            "UPDATE workspaces SET store_revision = store_revision + 1 WHERE workspace_id = ?",
            (workspace_id,),
        )
        conn.execute(
            """
            INSERT INTO memory_items (
                id, workspace_id, kind, title, content, canonical_key,
                status, revision, updated_at, provenance_json
            ) VALUES (?, ?, ?, ?, ?, ?, 'active', 1, ?, ?)
            """,
            (item_id, workspace_id, kind, title.strip(), content.strip(), ckey, ts, json.dumps(prov, ensure_ascii=False)),
        )
        conn.execute(
            """
            INSERT INTO memory_versions (item_id, revision, change_type, title, content, actor, created_at)
            VALUES (?, 1, 'create', ?, ?, ?, ?)
            """,
            (item_id, title.strip(), content.strip(), actor, ts),
        )
        conn.execute(
            "INSERT INTO memory_fts (item_id, workspace_id, title, content) VALUES (?, ?, ?, ?)",
            (item_id, workspace_id, title.strip(), content.strip()),
        )

        new_ws = conn.execute("SELECT store_revision FROM workspaces WHERE workspace_id = ?", (workspace_id,)).fetchone()
        new_row = conn.execute("SELECT * FROM memory_items WHERE id = ?", (item_id,)).fetchone()
        return {
            "storeRevision": new_ws["store_revision"],
            "item": _format_memory_item(conn, new_row),
        }


def update_memory_item_cas(
    workspace_id: str,
    item_id: str,
    expected_revision: int,
    title: str,
    content: str,
    actor: str = "web_user",
    change_type: str = "cas_update",
) -> dict[str, Any]:
    with get_conn() as conn:
        ts = now_hm()
        # Genuine atomic SQLite Compare-And-Swap
        cur = conn.execute(
            """
            UPDATE memory_items
            SET title = ?, content = ?, revision = revision + 1, updated_at = ?
            WHERE id = ? AND workspace_id = ? AND status = 'active' AND revision = ?
            """,
            (title.strip(), content.strip(), ts, item_id, workspace_id, expected_revision),
        )
        if cur.rowcount == 0:
            existing = conn.execute(
                "SELECT * FROM memory_items WHERE id = ? AND workspace_id = ?",
                (item_id, workspace_id),
            ).fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail={"code": "memory_not_found", "message": "记忆条目不存在"})
            if existing["status"] == "deleted":
                raise DomainConflictError(
                    409,
                    "memory_tombstoned",
                    "该记忆已被写入 Tombstone 删除，无法继续修订",
                    serverItem=_format_memory_item(conn, existing),
                )
            raise DomainConflictError(
                409,
                "revision_conflict",
                f"CAS 版本冲突：客户端基于 r{expected_revision} 提交，但服务端当前已是 r{existing['revision']}。本地草稿已受保护拦截，请人工对比合并。",
                expectedRevision=expected_revision,
                actualRevision=existing["revision"],
                serverItem=_format_memory_item(conn, existing),
            )

        conn.execute(
            "UPDATE workspaces SET store_revision = store_revision + 1 WHERE workspace_id = ?",
            (workspace_id,),
        )
        updated_row = conn.execute("SELECT * FROM memory_items WHERE id = ?", (item_id,)).fetchone()
        conn.execute(
            """
            INSERT INTO memory_versions (item_id, revision, change_type, title, content, actor, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (item_id, updated_row["revision"], change_type, title.strip(), content.strip(), actor, ts),
        )
        conn.execute("DELETE FROM memory_fts WHERE item_id = ?", (item_id,))
        conn.execute(
            "INSERT INTO memory_fts (item_id, workspace_id, title, content) VALUES (?, ?, ?, ?)",
            (item_id, workspace_id, title.strip(), content.strip()),
        )
        new_ws = conn.execute("SELECT store_revision FROM workspaces WHERE workspace_id = ?", (workspace_id,)).fetchone()
        return {
            "storeRevision": new_ws["store_revision"],
            "item": _format_memory_item(conn, updated_row),
        }


def simulate_background_agent_memory_write(workspace_id: str, item_id: str) -> dict[str, Any]:
    """Simulates a background Agent Runtime advancing the item's revision on SQLite.

    When the user subsequently clicks Save with their older expected_revision in the UI,
    update_memory_item_cas will genuinely fail with HTTP 409 revision_conflict.
    """
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM memory_items WHERE id = ? AND workspace_id = ? AND status = 'active'",
            (item_id, workspace_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": "memory_not_found", "message": "活跃记忆条目不存在"})
        current_rev = row["revision"]
        appended_content = f"{row['content']} [后台 Agent Runtime 于 {now_hm()} 并发写入了最新观察结论]"
        title = row["title"]

    return update_memory_item_cas(
        workspace_id=workspace_id,
        item_id=item_id,
        expected_revision=current_rev,
        title=title,
        content=appended_content,
        actor="agent_runtime_bg",
        change_type="agent_concurrent_write",
    )


def tombstone_memory_item(workspace_id: str, item_id: str, expected_revision: int | None = None) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM memory_items WHERE id = ? AND workspace_id = ?",
            (item_id, workspace_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": "memory_not_found", "message": "记忆条目不存在"})
        if row["status"] == "deleted":
            raise DomainConflictError(409, "already_tombstoned", "该条目已处于 Tombstone 状态")
        if expected_revision is not None and row["revision"] != expected_revision:
            raise DomainConflictError(
                409,
                "revision_conflict",
                f"删除前版本校验失败：期望 r{expected_revision}，实际 r{row['revision']}",
                expectedRevision=expected_revision,
                actualRevision=row["revision"],
                serverItem=_format_memory_item(conn, row),
            )

        ts = now_hm()
        new_rev = row["revision"] + 1
        conn.execute(
            "UPDATE memory_items SET status = 'deleted', revision = ?, updated_at = ? WHERE id = ?",
            (new_rev, ts, item_id),
        )
        conn.execute(
            "UPDATE workspaces SET store_revision = store_revision + 1 WHERE workspace_id = ?",
            (workspace_id,),
        )
        # Remove from active FTS5 recall index while keeping full audit history in memory_versions!
        conn.execute("DELETE FROM memory_fts WHERE item_id = ?", (item_id,))
        conn.execute(
            """
            INSERT INTO memory_versions (item_id, revision, change_type, title, content, actor, created_at)
            VALUES (?, ?, 'tombstone', ?, ?, 'web_user', ?)
            """,
            (item_id, new_rev, row["title"], row["content"], ts),
        )
        new_ws = conn.execute("SELECT store_revision FROM workspaces WHERE workspace_id = ?", (workspace_id,)).fetchone()
        tombstoned = conn.execute("SELECT * FROM memory_items WHERE id = ?", (item_id,)).fetchone()
        return {
            "storeRevision": new_ws["store_revision"],
            "tombstonedItem": _format_memory_item(conn, tombstoned),
        }


# ---------------------------------------------------------------------------
# Engine 2: Parameter-Bound Call Intent Approval State Machine
# ---------------------------------------------------------------------------

def create_call_intent(
    agent_id: str,
    tool_name: str,
    params: dict[str, Any],
    category_label: str,
    title: str,
    subtitle: str,
    description: str,
    boundary_note: str,
    group_id: str | None = None,
    auditor_verdict: str | None = None,
) -> dict[str, Any]:
    sha = canonical_params_sha256(tool_name, params)
    intent_id = f"ci-{uuid.uuid4().hex[:8]}"
    ts = now_hm()
    params_pretty = json.dumps(params, ensure_ascii=False, indent=2)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO call_intents (
                id, agent_id, group_id, category_label, title, subtitle,
                description, boundary_note, tool_name, params_json, params_sha256,
                auditor_verdict, status, execution_receipt_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?)
            """,
            (
                intent_id,
                agent_id,
                group_id,
                category_label,
                title,
                subtitle,
                description,
                boundary_note,
                tool_name,
                params_pretty,
                sha,
                auditor_verdict,
                ts,
            ),
        )
        row = conn.execute("SELECT * FROM call_intents WHERE id = ?", (intent_id,)).fetchone()
        return _format_intent(row)


def decide_call_intent(
    intent_id: str,
    decision: str,
    expected_params_sha256: str,
) -> dict[str, Any]:
    if decision not in ("approved", "rejected"):
        raise HTTPException(status_code=400, detail={"code": "invalid_decision", "message": "decision 仅支持 approved 或 rejected"})

    with get_conn() as conn:
        row = conn.execute("SELECT * FROM call_intents WHERE id = ?", (intent_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail={"code": "intent_not_found", "message": "审批单不存在"})

        # Idempotency / anti-replay check
        if row["status"] != "pending":
            raise DomainConflictError(
                409,
                "intent_already_decided",
                f"单次幂等拦截：审批单 {intent_id} 已处于 {row['status']} 终态，禁止重复执行外部副作用。",
                currentStatus=row["status"],
                intent=_format_intent(row),
            )

        # Parameter SHA-256 lock verification
        if expected_params_sha256 != row["params_sha256"]:
            raise DomainConflictError(
                409,
                "parameter_digest_mismatch",
                "参数摘要篡改拦截：提交的 expected_params_sha256 与服务端锁定参数不一致，已拒绝放行！",
                expectedSha256=expected_params_sha256,
                lockedSha256=row["params_sha256"],
            )

        ts = now_hm()
        receipt = None
        if decision == "approved":
            receipt = {
                "receiptId": f"rcpt-{uuid.uuid4().hex[:10]}",
                "toolName": row["tool_name"],
                "verifiedParamsSha256": row["params_sha256"],
                "executedAt": now_iso(),
                "outcome": "EXECUTED_ONCE_VERIFIED",
            }

        conn.execute(
            """
            UPDATE call_intents
            SET status = ?, execution_receipt_json = ?, decided_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (decision, json.dumps(receipt, ensure_ascii=False) if receipt else None, ts, intent_id),
        )

        if row["group_id"]:
            action_word = "已签批放行并生成单次回执" if decision == "approved" else "已被人工驳回"
            conn.execute(
                "INSERT INTO group_events (group_id, event_text, created_at) VALUES (?, ?, ?)",
                (
                    row["group_id"],
                    f"{ts} · Call Intent [{intent_id}] {action_word}（群聊发言槽已解除挂起）",
                    ts,
                ),
            )

        updated = conn.execute("SELECT * FROM call_intents WHERE id = ?", (intent_id,)).fetchone()
        return _format_intent(updated)


# ---------------------------------------------------------------------------
# Engine 3 & 4: Dual-Mode LLM / Scripted Agent Runtime + Group Handoff
# ---------------------------------------------------------------------------

def _try_live_llm(system_prompt: str, user_text: str) -> tuple[str, str] | None:
    api_key = os.environ.get("LLM_API_KEY")
    if not api_key:
        return None
    base_url = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.environ.get("LLM_MODEL", "gpt-4o-mini")
    t0 = time.perf_counter()
    try:
        resp = httpx.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_text},
                ],
                "temperature": 0.4,
                "max_tokens": 700,
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        ms = int((time.perf_counter() - t0) * 1000)
        return content, f"Live · {model} ({ms}ms)"
    except Exception:
        return None


def send_direct_message(agent_id: str, user_text: str) -> dict[str, Any]:
    text = user_text.strip()
    if not text:
        raise HTTPException(status_code=400, detail={"code": "empty_message", "message": "消息内容不能为空"})

    with get_conn() as conn:
        agent = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if not agent:
            raise HTTPException(status_code=404, detail={"code": "agent_not_found", "message": f"未知智能体: {agent_id}"})
        owner = conn.execute("SELECT preferred_address FROM owner_profile WHERE id = 1").fetchone()
        owner_name = owner["preferred_address"] if owner else "Leo"
        ws_id = agent["workspace_id"]

        user_msg_id = f"msg-{uuid.uuid4().hex[:8]}"
        ts = now_hm()
        conn.execute(
            "INSERT INTO messages (id, agent_id, role, content, created_at) VALUES (?, ?, 'user', ?, ?)",
            (user_msg_id, agent_id, text, ts),
        )

    # Check if user explicitly asks to remember something ("记住：" / "记住:")
    tool_traces: list[dict[str, str]] = []
    created_approval: dict[str, Any] | None = None

    rem_match = re.match(r"^(?:请帮我记住|帮我记住|记住)[：:\s]*(.+)$", text)
    if rem_match:
        fact_body = rem_match.group(1).strip()
        mem_res = create_memory_item(
            workspace_id=ws_id,
            kind="fact",
            title=fact_body[:28] + ("…" if len(fact_body) > 28 else ""),
            content=fact_body,
            actor=agent_id,
            source_type="chat_extraction",
        )
        tool_traces.append(
            {
                "tool": f"workspace_memory_create(ws='{ws_id}', kind='fact')",
                "summary": f"已持久化写入记忆 r1，工作区版本升至 storeRevision #{mem_res['storeRevision']}",
            }
        )

    # Recall active workspace memories
    recalled = search_workspace_memories(workspace_id=ws_id, query="")
    store_rev = recalled["storeRevision"]
    active_items = recalled["items"]
    tool_traces.append(
        {
            "tool": f"workspace_memory_recall(ws='{ws_id}')",
            "summary": f"读取 {len(active_items)} 条活跃记忆 (storeRevision #{store_rev})",
        }
    )

    # Check if user triggers a high-risk Call Intent proposal
    high_risk_keywords = ("审批", "Call Intent", "冻结", "归档", "发布变更", "排产", "下发")
    if any(k.lower() in text.lower() for k in high_risk_keywords) and not rem_match:
        params = {
            "requested_by": owner_name,
            "workspace_id": ws_id,
            "store_revision_bound": store_rev,
            "operation_summary": text[:80],
            "target_scope": "CONTROLLED_STAGING_GATE",
        }
        tool_name = "archive_verified_release_bundle" if agent_id != "xunjian" else "mes_submit_quarantine_ticket"
        created_approval = create_call_intent(
            agent_id=agent_id,
            tool_name=tool_name,
            params=params,
            category_label=f"Call Intent 单次参数锁定 · {agent['name']}",
            title=f"执行受控写操作：{text[:30]}",
            subtitle=f"绑定工作区 {ws_id} (r{store_rev}) · SHA-256 参数摘要已锁定",
            description="高风险外部写操作已自动挂起并释放执行态，须核对下方 JSON 参数与 SHA-256 指纹一致后方可单次放行。",
            boundary_note=json.loads(agent["policy_gates_json"])["blocked"],
        )
        tool_traces.append(
            {
                "tool": f"propose_call_intent(tool='{tool_name}')",
                "summary": f"已锁定参数 SHA-256 ({created_approval['paramsSha256'][:12]}…) 并挂起等待签批 [{created_approval['id']}]",
            }
        )

    mem_context = "\n".join(f"- [{m['kind']} r{m['revision']}] {m['title']}: {m['content']}" for m in active_items)
    sys_prompt = (
        f"{agent['system_prompt']}\n"
        f"用户称呼：{owner_name}\n"
        f"当前隔离工作区 {ws_id} (storeRevision #{store_rev}) 活跃记忆：\n{mem_context or '（暂无）'}\n"
        "请用简洁、结构化的中文回答。"
    )

    live = _try_live_llm(sys_prompt, text)
    if live:
        reply_text, model_badge = live
    elif rem_match:
        reply_text = (
            f"**核心结论**：{owner_name}，已将该约束写入隔离工作区 `{ws_id}` 的长期记忆库（当前 `storeRevision #{store_rev}`）。\n\n"
            f"- **写入内容**：{rem_match.group(1).strip()}\n"
            f"- **验证方式**：切换到左侧「工作区记忆 v2」选择 `{ws_id}` 即可检索、修订或测试 `409` 乐观锁保护。"
        )
        model_badge = "Scripted Harness · SQLite WAL"
    elif created_approval:
        reply_text = (
            f"**核心结论**：检测到外部写/高风险指令，已按三级权限门禁触发 **Call Intent 参数摘要绑定审批**（单号 `{created_approval['id']}`），当前未执行任何外部变更。\n\n"
            f"1. **参数指纹**：`{created_approval['paramsSha256'][:20]}…`（签批时后端强制比对 `expected_params_sha256`）\n"
            f"2. **下一步**：点击本消息下方或右侧抽屉中的 **「核对并审批」** 即可完成单次幂等放行。"
        )
        model_badge = "Scripted Harness · Call Intent Guard"
    else:
        top_mem = active_items[0] if active_items else None
        mem_quote = f"（已结合 `{ws_id}` 最新记忆 `r{top_mem['revision']} · {top_mem['title']}`）" if top_mem else ""
        reply_text = (
            f"**核心结论**：{owner_name}，我是 **{agent['name']}**{mem_quote}。针对「{text}」，当前处于 `{ws_id}` 受控沙箱内：\n\n"
            f"1. **只读边界（READ_AUTO）**：已自动检索本工作区 {len(active_items)} 条活跃记忆，未越权读取其他智能体私有工作区；\n"
            f"2. **写保护边界（CALL_INTENT）**：如需触发带 SHA-256 锁定的审批流，可发送包含「审批 / 归档 / 冻结」的指令进行实测。"
        )
        model_badge = "Scripted Harness · SQLite WAL"

    asst_msg_id = f"msg-{uuid.uuid4().hex[:8]}"
    mem_badge = f"读取记忆 r{store_rev} ({len(active_items)}条)"
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO messages (
                id, agent_id, role, content, tool_traces_json,
                approval_id, memory_badge, model_badge, created_at
            ) VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?, ?)
            """,
            (
                asst_msg_id,
                agent_id,
                reply_text,
                json.dumps(tool_traces, ensure_ascii=False),
                created_approval["id"] if created_approval else None,
                mem_badge,
                model_badge,
                now_hm(),
            ),
        )

    return get_bootstrap_state()


def send_controlled_group_message(
    group_id: str,
    user_text: str,
    mentions: list[str] | None = None,
    require_dual_audit: bool = True,
) -> dict[str, Any]:
    text = user_text.strip()
    if not text:
        raise HTTPException(status_code=400, detail={"code": "empty_message", "message": "群聊消息不能为空"})

    with get_conn() as conn:
        group = conn.execute("SELECT * FROM chat_groups WHERE id = ?", (group_id,)).fetchone()
        if not group:
            raise HTTPException(status_code=404, detail={"code": "group_not_found", "message": "群聊不存在"})

        # Guard 1: Pending Approval Slot Yielding
        blocking = conn.execute(
            "SELECT id, title FROM call_intents WHERE group_id = ? AND status = 'pending' LIMIT 1",
            (group_id,),
        ).fetchone()
        if blocking:
            raise DomainConflictError(
                409,
                "group_awaiting_approval",
                f"审批让槽保护生效：群内存在未决 Call Intent [{blocking['id']}]（{blocking['title']}）。在人工批准或驳回前禁止继续触发多 Agent Handoff，防止并发死循环。",
                blockingApprovalId=blocking["id"],
            )

        member_ids: list[str] = json.loads(group["member_ids_json"])
        used_budget: int = group["used_budget"]
        max_budget: int = group["max_budget"]

        # Resolve mentions from explicit list or @Name in text
        resolved_mentions: list[str] = [m for m in (mentions or []) if m in member_ids]
        if not resolved_mentions:
            agents_rows = conn.execute("SELECT id, name FROM agents").fetchall()
            for ar in agents_rows:
                short = ar["name"].split("·")[0].strip()
                if ar["id"] in member_ids and (f"@{short}" in text or f"@{ar['name']}" in text):
                    resolved_mentions.append(ar["id"])
        if not resolved_mentions:
            resolved_mentions = [m for m in member_ids if m != "shouzheng"][:1]
        if require_dual_audit and "shouzheng" in member_ids and "shouzheng" not in resolved_mentions:
            resolved_mentions.append("shouzheng")

        needed_steps = len(resolved_mentions[:2])
        # Guard 2: Handoff Step Budget Cap
        if used_budget + needed_steps > max_budget:
            raise DomainConflictError(
                429,
                "handoff_budget_exhausted",
                f"Handoff 预算上限拦截：当前已用 {used_budget}/{max_budget} 步，本次委派需 {needed_steps} 步。请先由人工重置预算后再继续调度，杜绝多 Agent 无限互调。",
                usedBudget=used_budget,
                maxBudget=max_budget,
                requestedSteps=needed_steps,
            )

        ts = now_hm()
        conn.execute(
            """
            INSERT INTO group_messages (id, group_id, author_kind, content, mentions_json, created_at)
            VALUES (?, ?, 'user', ?, ?, ?)
            """,
            (f"gm-{uuid.uuid4().hex[:8]}", group_id, text, json.dumps(resolved_mentions[:2], ensure_ascii=False), ts),
        )

    # Execute up to 2 controlled handoff steps sequentially
    targets = resolved_mentions[:2]
    created_intent: dict[str, Any] | None = None

    for idx, aid in enumerate(targets, start=1):
        with get_conn() as conn:
            ag = conn.execute("SELECT * FROM agents WHERE id = ?", (aid,)).fetchone()
            grp = conn.execute("SELECT * FROM chat_groups WHERE id = ?", (group_id,)).fetchone()
            new_used = grp["used_budget"] + 1
            conn.execute("UPDATE chat_groups SET used_budget = ? WHERE id = ?", (new_used, group_id))
            max_b = grp["max_budget"]

        is_auditor = aid == "shouzheng"
        if is_auditor:
            # Zero-write QA auditor signs VERIFIED_PASS and locks a Call Intent if high-risk keywords exist
            should_lock_intent = any(k in text for k in ("冻结", "隔离", "归档", "发布", "审批", "工单", "排产"))
            if should_lock_intent:
                primary_specialist = targets[0] if targets[0] != "shouzheng" else "linghang"
                created_intent = create_call_intent(
                    agent_id=primary_specialist,
                    group_id=group_id,
                    tool_name="controlled_group_commit_action",
                    params={
                        "group_id": group_id,
                        "request_summary": text[:80],
                        "auditor": "shouzheng",
                        "auditor_verdict": "VERIFIED_PASS",
                        "budget_step": f"{new_used}/{max_b}",
                    },
                    category_label="群聊双审 Call Intent · 参数摘要锁定",
                    title=f"双审通过待签批：{text[:28]}",
                    subtitle="业务智能体提议 + 守正签署 VERIFIED_PASS · SHA-256 已锁定",
                    description="已通过多智能体受控双审。群聊发言槽现已自动挂起，等待人类核验参数摘要后单次放行。",
                    boundary_note="质检官「守正」全程零写权限；未获人工签批前不触发外部状态变更。",
                    auditor_verdict="VERIFIED_PASS",
                )
            reply_body = (
                f"**独立反向质检完成（`VERIFIED_PASS`）**：\n"
                f"- 已核对前置成员推理依据与零越权写接口红线；\n"
                + (
                    f"- 已锁定参数摘要并生成待签批单 `{created_intent['id']}`，群聊自动挂起让槽。"
                    if created_intent
                    else "- 本轮仅涉及分析讨论，未触发高风险写操作。"
                )
            )
            handoff_tag = f"对抗质检 #{idx} · VERIFIED_PASS"
        else:
            recalled = search_workspace_memories(ag["workspace_id"])
            reply_body = (
                f"站在 **{ag['name']}** 视角（已召回 `{ag['workspace_id']}` 记忆 `r{recalled['storeRevision']}`）：\n"
                f"- 已针对「{text[:46]}」完成影响面评估与边界自检；\n"
                f"- 方案满足只读安全约束，提请独立质检复核。"
            )
            handoff_tag = f"受控 Handoff #{idx}"

        with get_conn() as conn:
            ts_step = now_hm()
            conn.execute(
                """
                INSERT INTO group_messages (
                    id, group_id, author_kind, agent_id, handoff_tag,
                    content, approval_id, model_badge, created_at
                ) VALUES (?, ?, 'agent', ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"gm-{uuid.uuid4().hex[:8]}",
                    group_id,
                    aid,
                    handoff_tag,
                    reply_body,
                    created_intent["id"] if (is_auditor and created_intent) else None,
                    f"Harness · 预算 {new_used}/{max_b}",
                    ts_step,
                ),
            )
            conn.execute(
                "INSERT INTO group_events (group_id, event_text, created_at) VALUES (?, ?, ?)",
                (
                    group_id,
                    f"{ts_step} · {handoff_tag}：{ag['name']} 完成响应（预算 {new_used}/{max_b}）",
                    ts_step,
                ),
            )

    return get_bootstrap_state()


def reset_group_handoff_budget(group_id: str, max_budget: int = 6) -> dict[str, Any]:
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE chat_groups SET used_budget = 0, max_budget = ? WHERE id = ?",
            (max_budget, group_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail={"code": "group_not_found", "message": "群聊不存在"})
        ts = now_hm()
        conn.execute(
            "INSERT INTO group_events (group_id, event_text, created_at) VALUES (?, ?, ?)",
            (group_id, f"{ts} · 人类 Owner 显式重置了群聊 Handoff 预算 (0/{max_budget})", ts),
        )
    return get_bootstrap_state()


# ---------------------------------------------------------------------------
# Engine 5 (v0.4): Cross-Workspace Version-Pinned Grants, Dynamic Create & Work
# ---------------------------------------------------------------------------

def _query_cross_grants(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT g.grant_id, g.source_workspace_id, g.source_item_id, g.pinned_revision,
               g.target_workspace_id, g.created_at,
               m.title, m.content, m.status AS current_status, m.revision AS current_revision
        FROM memory_cross_grants g
        JOIN memory_items m ON m.id = g.source_item_id
        ORDER BY g.rowid DESC
        """
    ).fetchall()
    out = []
    for r in rows:
        valid = r["current_status"] == "active" and r["current_revision"] == r["pinned_revision"]
        reason = (
            "版本一致，跨区只读借用生效中"
            if valid
            else (
                "源条目已被 Tombstone 删除，跨区授权自动失效"
                if r["current_status"] != "active"
                else f"源条目已从 r{r['pinned_revision']} 修订为 r{r['current_revision']}，旧授权自动失效防污染！"
            )
        )
        out.append(
            {
                "grantId": r["grant_id"],
                "sourceWorkspaceId": r["source_workspace_id"],
                "sourceItemId": r["source_item_id"],
                "sourceTitle": r["title"],
                "pinnedRevision": r["pinned_revision"],
                "currentRevision": r["current_revision"],
                "currentStatus": r["current_status"],
                "targetWorkspaceId": r["target_workspace_id"],
                "grantStatus": "VALID" if valid else "STALE_INVALIDATED",
                "statusNote": reason,
                "createdAt": r["created_at"],
            }
        )
    return out


def create_cross_workspace_grant(source_item_id: str, target_workspace_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        item = conn.execute("SELECT * FROM memory_items WHERE id = ?", (source_item_id,)).fetchone()
        if not item or item["status"] != "active":
            raise HTTPException(status_code=404, detail={"code": "source_memory_not_active", "message": "源记忆不存在或已删除"})
        target_ws = conn.execute("SELECT * FROM workspaces WHERE workspace_id = ?", (target_workspace_id,)).fetchone()
        if not target_ws:
            raise HTTPException(status_code=404, detail={"code": "target_ws_not_found", "message": "目标工作区不存在"})
        if item["workspace_id"] == target_workspace_id:
            raise DomainConflictError(409, "same_workspace_grant", "源工作区与目标工作区相同，无需跨区授权")

        grant_id = f"grt-{uuid.uuid4().hex[:8]}"
        conn.execute(
            """
            INSERT INTO memory_cross_grants (
                grant_id, source_workspace_id, source_item_id, pinned_revision, target_workspace_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_item_id, target_workspace_id)
            DO UPDATE SET pinned_revision = excluded.pinned_revision, created_at = excluded.created_at
            """,
            (grant_id, item["workspace_id"], source_item_id, item["revision"], target_workspace_id, now_iso()),
        )
    return get_bootstrap_state()


def repin_cross_workspace_grant(grant_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        gr = conn.execute("SELECT * FROM memory_cross_grants WHERE grant_id = ?", (grant_id,)).fetchone()
        if not gr:
            raise HTTPException(status_code=404, detail={"code": "grant_not_found", "message": "授权记录不存在"})
        item = conn.execute("SELECT * FROM memory_items WHERE id = ?", (gr["source_item_id"],)).fetchone()
        if not item or item["status"] != "active":
            raise DomainConflictError(409, "source_tombstoned", "源记忆已删除，无法重新对齐版本")
        conn.execute(
            "UPDATE memory_cross_grants SET pinned_revision = ?, created_at = ? WHERE grant_id = ?",
            (item["revision"], now_iso(), grant_id),
        )
    return get_bootstrap_state()


def create_custom_agent(
    name: str,
    role_label: str,
    shape: str = "star",
    color: str = "#8b5cf6",
    system_prompt: str = "",
) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail={"code": "empty_name", "message": "智能体名称不能为空"})
    agent_id = f"agt-{uuid.uuid4().hex[:6]}"
    ws_id = f"ws:{agent_id}"
    role = role_label.strip() or "专项受控助手"
    sys_p = system_prompt.strip() or f"你是专项智能体「{clean_name}」（{role}），严格遵守隔离工作区与三级权限门禁。"

    with get_conn() as conn:
        conn.execute(
            "INSERT INTO workspaces (workspace_id, label, store_revision, created_at) VALUES (?, ?, 0, ?)",
            (ws_id, f"{clean_name} 隔离工作区 ({ws_id})", now_iso()),
        )
        gates = {
            "readAuto": f"只读召回独立工作区 {ws_id} 记忆与只读诊断指标。",
            "approval": "外部写操作与正式成果归档强制绑定参数 SHA-256 摘要经单次签批。",
            "blocked": "物理不挂载高危生产库销毁与 OT 设备直写工具。",
        }
        conn.execute(
            """
            INSERT INTO agents (
                id, name, role_label, shape, color, is_default, model_label,
                workspace_id, execution_mode, skills_json, mcps_json,
                policy_gates_json, description, quick_prompts_json, system_prompt
            ) VALUES (?, ?, ?, ?, ?, 0, 'Harness · Function-Calling', ?, 'host', ?, ?, ?, ?, ?, ?)
            """,
            (
                agent_id,
                clean_name,
                role,
                shape if shape in ("blob", "hexagon", "square", "clover", "star", "spark", "cloud") else "star",
                color,
                ws_id,
                json.dumps(["workspace-memory-v2", "function-calling-guard"], ensure_ascii=False),
                json.dumps(["mcp__harness__memory_scoped"], ensure_ascii=False),
                json.dumps(gates, ensure_ascii=False),
                f"{clean_name} 的独立隔离工作区会话",
                json.dumps([f"记住：{clean_name} 的输出需先给结论再给证据", "请生成当前专项阶段归档审批单"], ensure_ascii=False),
                sys_p,
            ),
        )
    return {"createdAgentId": agent_id, "workspaceId": ws_id, "state": get_bootstrap_state()}


def create_custom_group(name: str, description: str, member_ids: list[str], max_budget: int = 6) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name or not member_ids:
        raise HTTPException(status_code=400, detail={"code": "invalid_group", "message": "请填写群聊名称并至少选择 1 位智能体"})
    gid = f"grp-{uuid.uuid4().hex[:6]}"
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO chat_groups (id, name, description, member_ids_json, used_budget, max_budget) VALUES (?, ?, ?, ?, 0, ?)",
            (gid, clean_name, description.strip() or "多智能体受控协同群聊", json.dumps(member_ids, ensure_ascii=False), max_budget),
        )
        conn.execute(
            "INSERT INTO group_events (group_id, event_text, created_at) VALUES (?, ?, ?)",
            (gid, f"{now_hm()} · 创建受控群聊「{clean_name}」，成员 {len(member_ids)} 位，预算上限 {max_budget} 步", now_hm()),
        )
    return {"createdGroupId": gid, "state": get_bootstrap_state()}


def _query_goals_and_routines(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    g_rows = conn.execute("SELECT * FROM personal_goals ORDER BY rowid DESC").fetchall()
    r_rows = conn.execute("SELECT * FROM cron_routines ORDER BY rowid ASC").fetchall()
    goals = [
        {
            "id": g["id"],
            "agentId": g["agent_id"],
            "title": g["title"],
            "state": g["state"],
            "statusLabel": g["status_label"],
            "usedRuns": g["used_runs"],
            "maxRuns": g["max_runs"],
            "criteria": json.loads(g["criteria_json"]),
            "runs": json.loads(g["runs_json"]),
            "promotedMemoryId": g["promoted_memory_id"],
        }
        for g in g_rows
    ]
    routines = [
        {
            "id": r["id"],
            "agentId": r["agent_id"],
            "title": r["title"],
            "cronExpr": r["cron_expr"],
            "timezone": r["timezone"],
            "status": r["status"],
            "deliveryChannel": r["delivery_channel"],
            "lastRun": r["last_run"],
        }
        for r in r_rows
    ]
    return goals, routines


def create_personal_goal(agent_id: str, title: str, criteria_lines: list[str], max_runs: int = 5) -> dict[str, Any]:
    gid = f"goal-{uuid.uuid4().hex[:6]}"
    crits = [{"text": c.strip(), "done": False} for c in criteria_lines if c.strip()] or [{"text": "输出经核验的结构化结论", "done": False}]
    runs = [{"status": "初始 Durable Goal 已建立", "time": now_hm(), "summary": f"已绑定智能体 {agent_id} 与步数预算上限 {max_runs}。"}]
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO personal_goals (
                id, agent_id, title, state, status_label, used_runs, max_runs,
                criteria_json, runs_json, promoted_memory_id, created_at
            ) VALUES (?, ?, ?, 'running', '进行中 · 已纳入预算账本', 1, ?, ?, ?, NULL, ?)
            """,
            (gid, agent_id, title.strip(), max_runs, json.dumps(crits, ensure_ascii=False), json.dumps(runs, ensure_ascii=False), now_iso()),
        )
    return get_bootstrap_state()


def advance_personal_goal(goal_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        g = conn.execute("SELECT * FROM personal_goals WHERE id = ?", (goal_id,)).fetchone()
        if not g:
            raise HTTPException(status_code=404, detail={"code": "goal_not_found", "message": "目标不存在"})
        if g["used_runs"] >= g["max_runs"]:
            raise DomainConflictError(429, "goal_budget_exhausted", f"已达该目标运行预算上限 ({g['used_runs']}/{g['max_runs']})")
        new_used = g["used_runs"] + 1
        crits = json.loads(g["criteria_json"])
        for c in crits:
            if not c["done"]:
                c["done"] = True
                break
        all_done = all(c["done"] for c in crits)
        new_state = "completed" if all_done else "running"
        new_label = "已完成 · 全部验收条件满足" if all_done else f"进行中 · 已推进第 {new_used}/{g['max_runs']} 步"
        runs = json.loads(g["runs_json"])
        runs.insert(0, {"status": f"受控推进 Step #{new_used}", "time": now_hm(), "summary": "已冻结快照执行单步调度并更新验收条件。"})
        conn.execute(
            """
            UPDATE personal_goals
            SET used_runs = ?, state = ?, status_label = ?, criteria_json = ?, runs_json = ?
            WHERE id = ?
            """,
            (new_used, new_state, new_label, json.dumps(crits, ensure_ascii=False), json.dumps(runs, ensure_ascii=False), goal_id),
        )
    return get_bootstrap_state()


def promote_goal_to_memory(goal_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        g = conn.execute("SELECT * FROM personal_goals WHERE id = ?", (goal_id,)).fetchone()
        if not g:
            raise HTTPException(status_code=404, detail={"code": "goal_not_found", "message": "目标不存在"})
        ag = conn.execute("SELECT workspace_id FROM agents WHERE id = ?", (g["agent_id"],)).fetchone()
        ws_id = ag["workspace_id"] if ag else "ws:main"
        crits = json.loads(g["criteria_json"])

    created = create_memory_item(
        workspace_id=ws_id,
        kind="lesson",
        title=f"目标沉淀：{g['title'][:26]}",
        content=f"来自目标 [{goal_id}]（消耗预算 {g['used_runs']}/{g['max_runs']}）：" + "；".join(c["text"] for c in crits),
        actor=g["agent_id"],
        source_type="goal_promotion",
    )
    with get_conn() as conn:
        conn.execute(
            "UPDATE personal_goals SET state = 'completed', promoted_memory_id = ?, status_label = '已完成并沉淀至长期记忆' WHERE id = ?",
            (created["item"]["id"], goal_id),
        )
    return {"promotedMemory": created["item"], "workspaceId": ws_id, "state": get_bootstrap_state()}


def trigger_cron_routine(routine_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE cron_routines SET last_run = ? WHERE id = ?",
            (f"刚刚 ({now_hm()}) · 只读快照汇总执行成功", routine_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail={"code": "routine_not_found", "message": "例行任务不存在"})
    return get_bootstrap_state()


def toggle_cron_routine(routine_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        r = conn.execute("SELECT status FROM cron_routines WHERE id = ?", (routine_id,)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail={"code": "routine_not_found", "message": "例行任务不存在"})
        nxt = "paused" if r["status"] == "active" else "active"
        conn.execute("UPDATE cron_routines SET status = ? WHERE id = ?", (nxt, routine_id))
    return get_bootstrap_state()
