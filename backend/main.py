"""FastAPI entrypoint for DotTeam Workbench (v0.4 Full Parity Edition)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Header, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .context_engine import compact_agent_context, list_context_compactions
from .db import get_conn, init_and_seed_db
from .durable_runtime import (
    get_durable_run_detail,
    get_effective_agent_manifest,
    iter_prepared_run_sse,
    list_durable_runs,
    prepare_durable_run,
    reconcile_ambiguous_frozen_run,
    recover_interrupted_runs,
    resume_durable_run_on_intent_decision,
    simulate_midflight_crash,
    steer_durable_run,
)
from .evals_runner import list_eval_runs, run_isolated_regression_evals
from .llm_provider import RUNTIME_LLM_CONFIG
from .observability import GLOBAL_TRACE_FUSE, list_trace_spans
from .services import (
    advance_personal_goal,
    create_cross_workspace_grant,
    create_custom_agent,
    create_custom_group,
    create_memory_item,
    create_personal_goal,
    decide_call_intent,
    get_bootstrap_state,
    promote_goal_to_memory,
    repin_cross_workspace_grant,
    reset_group_handoff_budget,
    search_workspace_memories,
    send_controlled_group_message,
    send_direct_message,
    simulate_background_agent_memory_write,
    toggle_cron_routine,
    tombstone_memory_item,
    trigger_cron_routine,
    update_memory_item_cas,
)

STATIC_DIR = Path(__file__).resolve().parent.parent / "frontend"


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_and_seed_db()
    # Gap #2: Startup Crash Recovery scan automatically re-hydrates read orphans & freezes write-window orphans!
    recover_interrupted_runs()
    yield


app = FastAPI(
    title="DotTeam Workbench API",
    description="Clean-room Personal AI Coordinator & Durable Multi-Agent Workbench (v0.4)",
    version="0.4.0",
    lifespan=lifespan,
)


class DirectChatRequest(BaseModel):
    content: str = Field(..., min_length=1)


class DurableStreamRunRequest(BaseModel):
    content: str = Field(..., min_length=1)
    idempotencyKey: str | None = None
    faultMode: Literal[
        "none",
        "read_429_retry",
        "write_uncertain_freeze",
        "spoof_blocked_tool",
        "oversized_tool_output",
        "trace_fuse_hang",
    ] = "none"


class SimulateCrashRequest(BaseModel):
    agentId: str = "xunjian"
    crashWindow: Literal["read_only_window", "external_write_window"] = "external_write_window"


class CompactContextRequest(BaseModel):
    tokenBudget: int = Field(default=260, ge=40, le=32000)
    keepRecentTurns: int = Field(default=2, ge=0, le=20)


class SteerRunRequest(BaseModel):
    steerNote: str = Field(..., min_length=1)


class ReconcileFrozenRunRequest(BaseModel):
    resolution: Literal["confirm_effect_applied", "confirm_safe_aborted"]
    operatorNote: str = ""


class GroupChatRequest(BaseModel):
    content: str = Field(..., min_length=1)
    mentions: list[str] = Field(default_factory=list)
    requireDualAudit: bool = True


class CreateMemoryRequest(BaseModel):
    kind: Literal["fact", "decision", "lesson", "open_loop"] = "fact"
    title: str = Field(..., min_length=1)
    content: str = Field(..., min_length=1)


class UpdateMemoryCasRequest(BaseModel):
    expectedRevision: int = Field(..., ge=1)
    title: str = Field(..., min_length=1)
    content: str = Field(..., min_length=1)


class CreateCrossGrantRequest(BaseModel):
    sourceItemId: str = Field(..., min_length=1)
    targetWorkspaceId: str = Field(..., min_length=1)


class DecideApprovalRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    expectedParamsSha256: str = Field(..., min_length=8)


class PreferencesRequest(BaseModel):
    preferredAddress: str | None = None
    theme: Literal["light", "dark"] | None = None
    followUpMode: Literal["queue", "steer"] | None = None


class LlmConfigUpdateRequest(BaseModel):
    apiKey: str | None = None
    baseUrl: str | None = None
    model: str | None = None
    clearKey: bool = False


class CreateAgentRequest(BaseModel):
    name: str = Field(..., min_length=1)
    roleLabel: str = "专项受控助手"
    shape: str = "star"
    color: str = "#8b5cf6"
    systemPrompt: str = ""


class CreateGroupRequest(BaseModel):
    name: str = Field(..., min_length=1)
    description: str = ""
    memberIds: list[str] = Field(..., min_length=1)
    maxBudget: int = Field(default=6, ge=1, le=20)


class CreateGoalRequest(BaseModel):
    agentId: str = "linghang"
    title: str = Field(..., min_length=1)
    criteria: list[str] = Field(default_factory=list)
    maxRuns: int = Field(default=5, ge=1, le=20)


@app.get("/api/health")
def api_health():
    return {"ok": True, "service": "dotteam-workbench", "version": "0.4.0"}


@app.get("/api/bootstrap")
def api_bootstrap():
    return get_bootstrap_state()


@app.post("/api/reset")
def api_reset():
    GLOBAL_TRACE_FUSE.reset()
    init_and_seed_db(force_reset=True)
    return get_bootstrap_state()


@app.patch("/api/preferences")
def api_update_preferences(req: PreferencesRequest):
    with get_conn() as conn:
        if req.preferredAddress:
            conn.execute("UPDATE owner_profile SET preferred_address = ? WHERE id = 1", (req.preferredAddress.strip(),))
        if req.theme:
            conn.execute("UPDATE owner_profile SET theme = ? WHERE id = 1", (req.theme,))
        if req.followUpMode:
            conn.execute("UPDATE owner_profile SET follow_up_mode = ? WHERE id = 1", (req.followUpMode,))
    return get_bootstrap_state()


@app.post("/api/runtime/llm-config")
def api_update_llm_config(req: LlmConfigUpdateRequest):
    if req.clearKey:
        RUNTIME_LLM_CONFIG.clear_override_key()
    RUNTIME_LLM_CONFIG.update(req.apiKey, req.baseUrl, req.model)
    return {"runtimeMode": RUNTIME_LLM_CONFIG.public_status(), "state": get_bootstrap_state()}


@app.post("/api/agents")
def api_create_agent(req: CreateAgentRequest):
    return create_custom_agent(
        name=req.name,
        role_label=req.roleLabel,
        shape=req.shape,
        color=req.color,
        system_prompt=req.systemPrompt,
    )


@app.get("/api/agents/{agent_id}/manifest")
def api_agent_manifest(agent_id: str):
    return get_effective_agent_manifest(agent_id)


@app.post("/api/agents/{agent_id}/messages")
def api_send_direct_message(agent_id: str, req: DirectChatRequest):
    return send_direct_message(agent_id, req.content)


@app.post("/api/agents/{agent_id}/context/compact")
def api_compact_agent_context(agent_id: str, req: CompactContextRequest):
    compaction = compact_agent_context(
        agent_id=agent_id,
        token_budget=req.tokenBudget,
        keep_recent_turns=req.keepRecentTurns,
    )
    return {"compaction": compaction, "state": get_bootstrap_state()}


@app.post("/api/agents/{agent_id}/runs/stream")
def api_stream_durable_run(
    agent_id: str,
    req: DurableStreamRunRequest,
    idempotency_key_hdr: str | None = Header(default=None, alias="Idempotency-Key"),
):
    effective_idem = req.idempotencyKey or idempotency_key_hdr
    run_info, reused = prepare_durable_run(
        agent_id=agent_id,
        user_prompt=req.content,
        idempotency_key=effective_idem,
    )
    gen = iter_prepared_run_sse(
        run_info=run_info,
        reused=reused,
        agent_id=agent_id,
        user_prompt=req.content,
        idempotency_key=effective_idem,
        fault_mode=req.faultMode,
    )
    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Durable-Run-Id": run_info["runId"],
        },
    )


@app.get("/api/runs")
def api_list_runs(limit: int = Query(default=25, ge=1, le=100)):
    return {"runs": list_durable_runs(limit=limit)}


@app.post("/api/runs/simulate-crash")
def api_simulate_crash(req: SimulateCrashRequest):
    run = simulate_midflight_crash(agent_id=req.agentId, crash_window=req.crashWindow)
    return {"crashedRun": run, "state": get_bootstrap_state()}


@app.post("/api/runs/recover-crashes")
def api_recover_crashes():
    report = recover_interrupted_runs()
    return {"recoveryReport": report, "state": get_bootstrap_state()}


@app.get("/api/runs/{run_id}")
def api_get_run(run_id: str):
    return get_durable_run_detail(run_id)


@app.post("/api/runs/{run_id}/steer")
def api_steer_run(run_id: str, req: SteerRunRequest):
    run = steer_durable_run(run_id, req.steerNote)
    return {"run": run, "state": get_bootstrap_state()}


@app.post("/api/runs/{run_id}/reconcile")
def api_reconcile_frozen_run(run_id: str, req: ReconcileFrozenRunRequest):
    run = reconcile_ambiguous_frozen_run(run_id, req.resolution, req.operatorNote)
    return {"run": run, "state": get_bootstrap_state()}


@app.post("/api/groups")
def api_create_group(req: CreateGroupRequest):
    return create_custom_group(
        name=req.name,
        description=req.description,
        member_ids=req.memberIds,
        max_budget=req.maxBudget,
    )


@app.post("/api/groups/{group_id}/messages")
def api_send_group_message(group_id: str, req: GroupChatRequest):
    return send_controlled_group_message(
        group_id=group_id,
        user_text=req.content,
        mentions=req.mentions,
        require_dual_audit=req.requireDualAudit,
    )


@app.post("/api/groups/{group_id}/reset-budget")
def api_reset_group_budget(group_id: str, max_budget: int = Query(default=6, ge=1, le=20)):
    return reset_group_handoff_budget(group_id, max_budget=max_budget)


@app.post("/api/goals")
def api_create_goal(req: CreateGoalRequest):
    return create_personal_goal(req.agentId, req.title, req.criteria, req.maxRuns)


@app.post("/api/goals/{goal_id}/advance")
def api_advance_goal(goal_id: str):
    return advance_personal_goal(goal_id)


@app.post("/api/goals/{goal_id}/promote-memory")
def api_promote_goal_memory(goal_id: str):
    return promote_goal_to_memory(goal_id)


@app.post("/api/routines/{routine_id}/trigger")
def api_trigger_routine(routine_id: str):
    return trigger_cron_routine(routine_id)


@app.post("/api/routines/{routine_id}/toggle")
def api_toggle_routine(routine_id: str):
    return toggle_cron_routine(routine_id)


@app.get("/api/workspaces/{workspace_id}/memories")
def api_list_memories(
    workspace_id: str,
    q: str = "",
    kind: str = "all",
    include_deleted: bool = False,
):
    return search_workspace_memories(
        workspace_id=workspace_id,
        query=q,
        kind=kind,
        include_deleted=include_deleted,
    )


@app.post("/api/workspaces/{workspace_id}/memories")
def api_create_memory(workspace_id: str, req: CreateMemoryRequest):
    return create_memory_item(
        workspace_id=workspace_id,
        kind=req.kind,
        title=req.title,
        content=req.content,
    )


@app.patch("/api/workspaces/{workspace_id}/memories/{item_id}")
def api_update_memory_cas(workspace_id: str, item_id: str, req: UpdateMemoryCasRequest):
    return update_memory_item_cas(
        workspace_id=workspace_id,
        item_id=item_id,
        expected_revision=req.expectedRevision,
        title=req.title,
        content=req.content,
    )


@app.post("/api/workspaces/{workspace_id}/memories/{item_id}/simulate-concurrent-write")
def api_simulate_concurrent_write(workspace_id: str, item_id: str):
    return simulate_background_agent_memory_write(workspace_id=workspace_id, item_id=item_id)


@app.delete("/api/workspaces/{workspace_id}/memories/{item_id}")
def api_tombstone_memory(
    workspace_id: str,
    item_id: str,
    expected_revision: int | None = Query(default=None),
):
    return tombstone_memory_item(
        workspace_id=workspace_id,
        item_id=item_id,
        expected_revision=expected_revision,
    )


@app.post("/api/memory-grants")
def api_create_cross_grant(req: CreateCrossGrantRequest):
    return create_cross_workspace_grant(req.sourceItemId, req.targetWorkspaceId)


@app.post("/api/memory-grants/{grant_id}/repin")
def api_repin_cross_grant(grant_id: str):
    return repin_cross_workspace_grant(grant_id)


@app.post("/api/approvals/{intent_id}/decide")
def api_decide_approval(intent_id: str, req: DecideApprovalRequest):
    intent = decide_call_intent(
        intent_id=intent_id,
        decision=req.decision,
        expected_params_sha256=req.expectedParamsSha256,
    )
    resumed_run = resume_durable_run_on_intent_decision(intent)
    return {
        "decidedIntent": intent,
        "resumedRun": resumed_run,
        "state": get_bootstrap_state(),
    }


@app.post("/api/evals/run")
def api_run_evals():
    report = run_isolated_regression_evals()
    return {"evalReport": report, "state": get_bootstrap_state()}


@app.get("/api/evals")
def api_list_evals():
    return {"evalRuns": list_eval_runs()}


@app.get("/api/observability/traces")
def api_list_traces():
    return {
        "circuitOpen": GLOBAL_TRACE_FUSE.is_open(),
        "spans": list_trace_spans(),
        "compactions": list_context_compactions(),
    }


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def serve_index():
    return FileResponse(str(STATIC_DIR / "index.html"))
