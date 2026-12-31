<div align="center">

# DotTeam

**A controllable, durable Multi-Agent & Personal AI Coordinator Workbench — with SQLite FTS5 + CAS optimistic-lock memory, version-pinned cross-workspace grants, SHA-256 parameter-locked Call Intent approvals, crash recovery, and clean-snapshot offline benchmarks.**

[![CI](https://github.com/codingcode1101/DotTeam/actions/workflows/ci.yml/badge.svg)](https://github.com/codingcode1101/DotTeam/actions/workflows/ci.yml)
[![Pages](https://github.com/codingcode1101/DotTeam/actions/workflows/pages.yml/badge.svg)](https://codingcode1101.github.io/DotTeam/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)
[![Python](https://img.shields.io/badge/python-%E2%89%A53.11-blue)](./pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-SQLite%20WAL%2FFTS5-009688)](./backend/main.py)
[![Tests](https://img.shields.io/badge/tests-18%20passing-success)](./tests/test_workbench.py)
[![Benchmark](https://img.shields.io/badge/offline%20eval-6%2F6%20(100%25)-brightgreen)](./evals/BENCHMARK_REPORT.md)

[简体中文](./README.zh-CN.md) | **English**

<br/>

[![Live Interactive Showcase](https://img.shields.io/badge/🚀_Live_Showcase-Interactive_Workbench_(No_Login)-0284c7?style=for-the-badge)](https://codingcode1101.github.io/DotTeam/)

**👉 [Open Live Interactive Showcase: https://codingcode1101.github.io/DotTeam/](https://codingcode1101.github.io/DotTeam/)**  
<sub>No installation or API key needed. Try **SSE Function-Calling fault drills** (`429` backoff / write-timeout freeze / `403` hard block), **`Call Intent` SHA-256 tamper rejection**, **Memory `CAS 409` draft protection & version-pinned grant invalidation**, **`Crash Recovery`**, and **6/6 offline evals** right in your browser (source: <a href="./showcase"><code>./showcase</code></a>).</sub>

<br/>

[![DotTeam Live Demo Preview](./docs/demo/dotteam-preview.gif)](https://github.com/codingcode1101/DotTeam/raw/main/docs/demo/dotteam-demo.mp4)

<sub>Click the preview above to watch/download the full 1080p 50s demo video with ambient audio &amp; real-backend captures (<code>docs/demo/dotteam-demo.mp4</code>, 1.90 MB)</sub>

</div>

---

## Why DotTeam?

Most multi-agent demos are either stateless prompt wrappers or frontend-only mocks. **DotTeam** implements the core reliability patterns of a personal AI coordinator as **verifiable backend state machines and SQLite constraints** rather than prompt-only instructions:

```text
  [1. Tool Boundary]     OpenAI `tools` Manifest (physical unmount) + `before_tool_call_guard` (HTTP 403)
          │
          ▼
  [2. Durable Runtime]   Single-Writer Lock + Idempotency-Key + 429 Read Backoff vs. Write `ambiguous_frozen`
          │
          ▼
  [3. Human-in-the-Loop] Canonical JSON SHA-256 Call Intent + Zero-Memory Suspend + In-Place Checkpoint Wakeup
          │
          ▼
  [4. Memory Governance] Isolated SQLite FTS5 + CAS `409` Draft Protection + Tombstone + Version-Pinned Grants
          │
          ▼
  [5. Context & Evals]   Head/Tail Artifact Offload + `<conversation-summary>` + Telemetry Fuse + 6/6 Snapshot Evals
```

See [ARCHITECTURE.md](./ARCHITECTURE.md) for the full state machine diagrams and database invariants.

---

## Verified Engineering Metrics

All metrics below are reproduced offline via `uv run pytest -v` and `uv run python evals/run_evals.py` (zero API cost):

| Metric / Mechanism | Verified Result | Evidence |
| :--- | :--- | :--- |
| **End-to-End Test Suite** | **18 passed / 0 failed** (4.85s) | [tests/test_workbench.py](./tests/test_workbench.py) |
| **Clean-Snapshot Regression Evals** | **6/6 (100% PASS)** in **827.3 ms** (zero live DB pollution) | [evals/BENCHMARK_REPORT.md](./evals/BENCHMARK_REPORT.md) |
| **Security & Tamper Block Rate** | **100.0%** (unmounted `BLOCKED` tool `403` + forged `SHA-256` intent `409`) | `backend/durable_runtime.py` |
| **Side-Effect Safety Rate** | **100.0%** (`L1` read `429` backoff retry vs. `L3` write timeout `ambiguous_frozen`) | `backend/durable_runtime.py` |
| **Memory CAS Consistency** | **100.0%** (cross-workspace isolation + atomic `expectedRevision` → `409`) | `backend/services.py` |
| **Oversized Tool Token Reduction** | **83.1%** (head/tail truncation + SHA-256 `.log` artifact offload) | `backend/context_engine.py` |
| **Multi-Turn History Compression** | **53.0%** (`<conversation-summary>` XML rolling compaction) | `backend/context_engine.py` |
| **Telemetry Fuse Bypass Latency** | **76.77 ms** under simulated 400 ms hanging exporter (main run unaffected) | `backend/observability.py` |

---

## Key Features

1. **Native Function-Calling Dual-Mode Loop (Live / Mock)**: Canonical OpenAI `tools` multi-turn protocol (`messages → tool_calls → tool_call_id → messages`). Plug in any OpenAI-compatible API key (OpenAI / DeepSeek / Zhipu GLM / Qwen) in `#/settings` or leave blank for the deterministic `ScriptedMockToolModel`.
2. **Pi-Style Durable Checkpoints & Crash Recovery**: Session-level single-writer lock, `Idempotency-Key` deduplication with payload-mismatch `409` protection, and a startup/on-demand **Crash Recovery scanner** (auto-resumes read-only orphans and auto-freezes in-flight external write orphans as `ambiguous_frozen`).
3. **Workspace Memory v2**: Physically isolated workspaces, SQLite **FTS5** full-text search, atomic SQL **CAS optimistic locking** (`HTTP 409 revision_conflict` preserving unsaved user drafts), **Tombstone soft-delete** audit trails, and **version-pinned cross-workspace grants** (auto-invalidating as `STALE_INVALIDATED` on source edits).
4. **Call Intent Approvals & Multi-Agent Dual-Audit**: High-risk writes compute canonical JSON `params_sha256` with `409` tamper/replay rejection; group chats enforce step budgets (`429`), pending-approval slot yielding (`409`), and zero-write QA auditor (`VERIFIED_PASS`) review.
5. **Interactive Three-Column Workbench UI**: Light/Dark themes, `⌘K / Ctrl+K` command palette, dynamic agent/group creation with auto-isolated workspaces, 6 fault-injection drill modes, `#/runs` durable checkpoint ledger, `#/evals` ablation scorecard, and `#/work` Goals & Cron routines.

---

## Quick Start

Requires Python `>=3.11` and [`uv`](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/codingcode1101/DotTeam.git
cd DotTeam

# 1. Install dependencies
uv sync

# 2. (Optional) Configure a live OpenAI-compatible LLM
cp .env.example .env

# 3. Start the full-stack workbench
uv run uvicorn backend.main:app --host 127.0.0.1 --port 8090
```

Open **http://127.0.0.1:8090** in your browser. Press `Ctrl+K` / `⌘K` for the command palette, or reset the SQLite seed data from the top bar.

### Run Tests & Offline Benchmarks

```bash
# Run all 18 end-to-end tests
uv run pytest -v

# Reproduce the 6-case clean-snapshot benchmark report
uv run python evals/run_evals.py
```

---

## Scope, Boundaries & Attribution

- **Offline vs. Live verification**: The 18 automated tests and 6/6 benchmark metrics run deterministically against disposable SQLite snapshots and the protocol-identical `ScriptedMockToolModel`. Live OpenAI-compatible `/chat/completions` Function Calling is configurable via `.env` or `#/settings` (API keys remain in process memory only), while CI stays credential-free and reproducible.
- **Interactive showcase note**: `https://codingcode1101.github.io/DotTeam/` uses `showcase/mock-api.js` to faithfully emulate backend contracts in browser memory for zero-setup exploration.
- **Inspiration**: Architectural concepts (durable checkpoints, zero-memory approval suspension, workspace-isolated CAS memory, controlled multi-agent handoff budgets, and non-blocking telemetry fuses) were studied from the public **OpenDot** design demo and cleanly re-implemented from scratch in Python / FastAPI / SQLite.

## License

[MIT](./LICENSE) © 2026 Leo (Junwei Liu)
