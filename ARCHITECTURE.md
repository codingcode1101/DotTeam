# Architecture & Engineering Invariants — DotTeam

DotTeam is a clean-room, full-stack **Controllable Multi-Agent & Durable Function-Calling Workbench** implemented in Python (`FastAPI` + `SQLite WAL/FTS5` + `SSE`) and vanilla JS/CSS. It enforces safety, concurrency, and recovery invariants in backend code and database constraints rather than relying on prompt instructions.

---

## 1. Layered System Topology

```mermaid
flowchart TD
    UI["Frontend Workbench (Vanilla JS + CSS)\n⌘K Palette · SSE Stream Viewer · Fault Drill Bar · Evals View"]
    API["FastAPI Control Plane (backend/main.py)\nREST + text/event-stream SSE + Startup Crash Recovery"]

    subgraph CORE["Harness Core Engines"]
        FC["Dual-Mode Function-Calling Provider\n(backend/llm_provider.py)\nLive OpenAI-Compatible API / Mock FC Double"]
        DR["Durable Checkpointed Runtime\n(backend/durable_runtime.py)\nSingle-Writer Lock · Idempotency-Key · 4-Tier Recovery"]
        MEM["Workspace Memory v2\n(backend/services.py)\nFTS5 · CAS 409 · Tombstone · Version-Pinned Grants"]
        CTX["Context Engineering\n(backend/context_engine.py)\nHead/Tail Artifact Offload · <conversation-summary>"]
        OBS["Non-Blocking Telemetry Fuse\n(backend/observability.py)\nByte-Cap · Timeout Circuit Breaker"]
        EV["Clean-Snapshot Evals Runner\n(backend/evals_runner.py)\nIsolated Temp SQLite · 6 Golden Cases"]
    end

    DB[("SQLite (WAL + FTS5)\ndata/workbench.db")]

    UI -->|"HTTP / SSE"| API
    API --> DR & MEM & CTX & OBS & EV
    DR --> FC & MEM & CTX & OBS
    DR & MEM & CTX & OBS & EV --> DB
```

---

## 2. Core State Machines & Invariants

### 2.1 Durable Run & Four-Tier Side-Effect Recovery

Every agent invocation creates a persisted `durable_runs` row guarded by a session-level single-writer lock (`writer_lock_active = 1`) and appends step-level records to `run_checkpoints`.

```mermaid
stateDiagram-v2
    [*] --> checkpointed: Acquire writer lock + persist request_sha256
    checkpointed --> running: Enter Function-Calling loop
    running --> completed: Finish turns + emit SSE streamDigest
    running --> awaiting_approval: CALL_INTENT intercepted (release writer lock)
    awaiting_approval --> completed: SHA-256 verified approval → in-place wakeup
    awaiting_approval --> failed: Human rejection
    running --> ambiguous_frozen: L3_EXTERNAL_MUTATION timeout/crash (no blind retry)
    ambiguous_frozen --> completed: Human confirms effect applied
    ambiguous_frozen --> failed: Human confirms effect aborted
```

| Side-Effect Class | Failure Behavior | Rationale |
| :--- | :--- | :--- |
| `L0_NONE` / `L1_IDEMPOTENT_READ` | Bounded backoff retry on `429`; auto-resume on crash | Safe to re-execute without duplicating external state |
| `L2_LOCAL_MEM_WRITE` | Protected by SQLite transactions & CAS `expectedRevision` | Locally auditable via `memory_versions` |
| `L3_EXTERNAL_MUTATION` | **Never auto-retried** on uncertain timeout/crash → `ambiguous_frozen` | Prevents duplicate tickets, orders, or billing |

### 2.2 Workspace Memory v2 & Cross-Workspace Version-Pinned Grants

1. **Physical Isolation**: Every agent owns a distinct `workspace_id` (`ws:main`, `ws:codeforge`, `ws:inspector`, `ws:sentinel`, or dynamically created `ws:agt-*`).
2. **Optimistic Locking (CAS)**: Updates run atomically via:
   ```sql
   UPDATE memory_items
   SET title = ?, content = ?, revision = revision + 1, updated_at = ?
   WHERE id = ? AND workspace_id = ? AND status = 'active' AND revision = ?;
   ```
   A zero-row update raises `HTTP 409 revision_conflict` returning `serverItem`; the UI preserves the user's unsaved draft instead of overwriting silently.
3. **Tombstone Soft-Delete**: Deletes mark `status = 'deleted'`, remove the row from the active `memory_fts` index, and append a `tombstone` record to `memory_versions`.
4. **Version-Pinned Cross-Workspace Grants (`memory_cross_grants`)**: Borrowing a memory item into another workspace pins its `pinned_revision`. Whenever the source item is revised or tombstoned, the grant immediately transitions to `STALE_INVALIDATED` during recall until a human explicitly re-pins it.

### 2.3 Call Intent Parameter-Bound Approval

High-risk tool calls (`CALL_INTENT`) are never executed directly inside the model loop:
- Canonical JSON (`sort_keys=True`, compact separators) is hashed with `SHA-256`.
- Approval requests must supply `expectedParamsSha256`. Any mismatch returns `HTTP 409 parameter_digest_mismatch`.
- Re-submitting an approval on a decided intent returns `HTTP 409 intent_already_decided`.
- Upon approval, `resume_durable_run_on_intent_decision` wakes up the suspended run directly from SQLite checkpoints without replaying completed read steps.

### 2.4 Zero-Trust Tool Boundary

`BLOCKED` tools (`plc_write_register`, `prod_db_drop_table`) are:
1. **Physically omitted** from the agent's exported OpenAI `tools` manifest; and
2. **Hard-rejected (`HTTP 403 tool_physically_blocked`)** by `before_tool_call_guard` even if a compromised/injected model emits a forged `tool_call`.
