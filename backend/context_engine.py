"""Context Engineering Engine for DotTeam Workbench (v0.3).

Implements two core Agent Harness context-management primitives:
1. Head/Tail Tool Output Truncation + Content-Addressed Artifact Offload:
   - Oversized read outputs (> max_inline_chars) keep head + tail slices in prompt context
     while writing the full raw payload to data/artifacts/tool_<name>_<sha256>.txt.
2. Token Budget Guard & Rolling <conversation-summary> Compaction:
   - Preserves recent N turns verbatim while compressing older turns into a structured
     <conversation-summary> XML block when history exceeds token_budget.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from .db import get_conn, get_db_path, now_iso


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", text))
    other_count = max(0, len(text) - cjk_count)
    return max(1, int(round(cjk_count * 1.45 + other_count / 3.8)))


def get_artifacts_dir() -> Path:
    art_dir = get_db_path().parent / "artifacts"
    art_dir.mkdir(parents=True, exist_ok=True)
    return art_dir


def offload_oversized_tool_output(
    raw_text: str,
    tool_name: str,
    max_inline_chars: int = 700,
    head_chars: int = 260,
    tail_chars: int = 200,
) -> dict[str, Any]:
    raw_bytes = raw_text.encode("utf-8")
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    tokens_raw = estimate_tokens(raw_text)

    if len(raw_text) <= max_inline_chars:
        return {
            "truncated": False,
            "toolName": tool_name,
            "rawChars": len(raw_text),
            "inlineChars": len(raw_text),
            "omittedChars": 0,
            "tokensBefore": tokens_raw,
            "tokensAfter": tokens_raw,
            "artifactFile": None,
            "artifactSha256": sha256_hex,
            "inlineText": raw_text,
        }

    safe_tool = re.sub(r"[^A-Za-z0-9_-]", "_", tool_name)
    art_file = get_artifacts_dir() / f"tool_{safe_tool}_{sha256_hex[:12]}.log"
    art_file.write_text(raw_text, encoding="utf-8")

    omitted = max(0, len(raw_text) - head_chars - tail_chars)
    inline_text = (
        f"{raw_text[:head_chars]}\n"
        f"... [Context Guard 头尾截断：已省略中间 {omitted} 字符 | 全文已落盘 Artifact: {art_file.name} | sha256:{sha256_hex[:16]}…] ...\n"
        f"{raw_text[-tail_chars:]}"
    )
    tokens_after = estimate_tokens(inline_text)
    return {
        "truncated": True,
        "toolName": tool_name,
        "rawChars": len(raw_text),
        "inlineChars": len(inline_text),
        "omittedChars": omitted,
        "tokensBefore": tokens_raw,
        "tokensAfter": tokens_after,
        "artifactFile": str(art_file),
        "artifactName": art_file.name,
        "artifactSha256": sha256_hex,
        "inlineText": inline_text,
    }


def build_conversation_summary_xml(evicted_messages: list[dict[str, Any]], max_bullet_chars: int = 72) -> str:
    user_intents: list[str] = []
    assistant_outcomes: list[str] = []
    approvals_linked: list[str] = []

    for m in evicted_messages:
        clean_line = re.sub(r"\s+", " ", m["content"]).strip()
        snippet = clean_line[:max_bullet_chars] + ("…" if len(clean_line) > max_bullet_chars else "")
        if m["role"] == "user":
            user_intents.append(f"  - [{m['time']}] 用户委托: {snippet}")
        else:
            assistant_outcomes.append(f"  - [{m['time']}] 结论回执: {snippet}")
        if m.get("approval_id"):
            approvals_linked.append(m["approval_id"])

    lines = [
        f'<conversation-summary evicted_turns="{len(evicted_messages)}">',
        "  <user-intents>",
        *(user_intents[-4:] or ["  - (无历史用户委托)"]),
        "  </user-intents>",
        "  <verified-outcomes>",
        *(assistant_outcomes[-4:] or ["  - (无历史助手回执)"]),
        "  </verified-outcomes>",
    ]
    if approvals_linked:
        lines.append(f'  <linked-call-intents ids="{",".join(approvals_linked)}" />')
    lines.append("</conversation-summary>")
    return "\n".join(lines)


def compact_agent_context(
    agent_id: str,
    token_budget: int = 360,
    keep_recent_turns: int = 2,
    persist_record: bool = True,
) -> dict[str, Any]:
    with get_conn() as conn:
        agent = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if not agent:
            raise HTTPException(status_code=404, detail={"code": "agent_not_found", "message": f"未知智能体: {agent_id}"})

        msg_rows = conn.execute(
            "SELECT id, role, content, approval_id, created_at AS time FROM messages WHERE agent_id = ? ORDER BY rowid ASC",
            (agent_id,),
        ).fetchall()
        messages = [dict(r) for r in msg_rows]

    raw_history_text = "\n\n".join(f"[{m['role']}] {m['content']}" for m in messages)
    tokens_before = estimate_tokens(raw_history_text)

    if tokens_before <= token_budget or len(messages) <= keep_recent_turns:
        return {
            "compacted": False,
            "agentId": agent_id,
            "tokenBudget": token_budget,
            "totalTurns": len(messages),
            "evictedTurns": 0,
            "keptRecentTurns": len(messages),
            "tokensBefore": tokens_before,
            "tokensAfter": tokens_before,
            "compressionRatio": 1.0,
            "summaryXml": "",
            "assembledPreview": raw_history_text,
        }

    evicted = messages[:-keep_recent_turns] if keep_recent_turns > 0 else messages
    kept = messages[-keep_recent_turns:] if keep_recent_turns > 0 else []
    kept_text = "\n\n".join(f"[{m['role']}] {m['content']}" for m in kept)

    # Adaptive summary tightness if budget is very tight
    summary_xml = build_conversation_summary_xml(evicted, max_bullet_chars=64)
    assembled = f"{summary_xml}\n\n<!-- Recent Verbatim Turns ({len(kept)}) -->\n{kept_text}"
    tokens_after = estimate_tokens(assembled)

    if tokens_after > token_budget:
        summary_xml = build_conversation_summary_xml(evicted[:2], max_bullet_chars=32)
        assembled = f"{summary_xml}\n\n<!-- Recent Verbatim Turns ({len(kept)}) -->\n{kept_text}"
        tokens_after = estimate_tokens(assembled)

    ratio = round(tokens_after / max(1, tokens_before), 3)
    compaction_id = f"cmp-{uuid.uuid4().hex[:8]}"

    if persist_record:
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO context_compactions (
                    id, agent_id, token_budget, tokens_before, tokens_after,
                    evicted_turns, kept_recent_turns, summary_xml, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    compaction_id,
                    agent_id,
                    token_budget,
                    tokens_before,
                    tokens_after,
                    len(evicted),
                    len(kept),
                    summary_xml,
                    now_iso(),
                ),
            )

    return {
        "compactionId": compaction_id,
        "compacted": True,
        "agentId": agent_id,
        "tokenBudget": token_budget,
        "totalTurns": len(messages),
        "evictedTurns": len(evicted),
        "keptRecentTurns": len(kept),
        "tokensBefore": tokens_before,
        "tokensAfter": tokens_after,
        "compressionRatio": ratio,
        "summaryXml": summary_xml,
        "assembledPreview": assembled,
    }


def list_context_compactions(limit: int = 20) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM context_compactions ORDER BY rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {
            "id": r["id"],
            "agentId": r["agent_id"],
            "tokenBudget": r["token_budget"],
            "tokensBefore": r["tokens_before"],
            "tokensAfter": r["tokens_after"],
            "evictedTurns": r["evicted_turns"],
            "keptRecentTurns": r["kept_recent_turns"],
            "summaryXml": r["summary_xml"],
            "createdAt": r["created_at"],
        }
        for r in rows
    ]
