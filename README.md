<div align="center">

# DotTeam

**A controllable, durable Multi-Agent & Personal AI Coordinator Workbench — with SQLite FTS5 + CAS optimistic-lock memory, version-pinned cross-workspace grants, SHA-256 parameter-locked Call Intent approvals, crash recovery, and clean-snapshot offline benchmarks.**

[![CI](https://github.com/codingcode1101/DotTeam/actions/workflows/ci.yml/badge.svg)](https://github.com/codingcode1101/DotTeam/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)
[![Python](https://img.shields.io/badge/python-%E2%89%A53.11-blue)](./pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-SQLite%20WAL%2FFTS5-009688)](./backend/main.py)
[![Tests](https://img.shields.io/badge/tests-18%20passing-success)](./tests/test_workbench.py)
[![Benchmark](https://img.shields.io/badge/offline%20eval-6%2F6%20(100%25)-brightgreen)](./evals/BENCHMARK_REPORT.md)

Clean-room Python / FastAPI / SQLite full-stack implementation · Zero-config offline Mock Function-Calling + Optional Live OpenAI-Compatible APIs (OpenAI / DeepSeek / GLM / Qwen)

<br/>

[![Live Interactive Showcase](https://img.shields.io/badge/🚀_Live_Showcase-在线交互演示工作台_(免登录)-0284c7?style=for-the-badge)](https://codingcode1101.github.io/DotTeam/)

**👉 [点击直达在线交互体验：https://codingcode1101.github.io/DotTeam/](https://codingcode1101.github.io/DotTeam/)**  
<sub>免安装免配 Key，在浏览器内直接体验 **SSE Function-Calling 故障演练**（`429` 退避 / 写超时冻结 / `403` 硬拦截）、**`Call Intent` SHA-256 篡改拦截**、**记忆库 `CAS 409` 草稿保护与跨区版本授权失效**、**`Crash Recovery` 强杀恢复** 及 **6/6 离线评测**（源码见 <a href="./showcase"><code>./showcase</code></a>；完整 SQLite WAL/FTS5 与真实 LLM 请克隆本地运行）</sub>

<br/>

[![DotTeam Live Demo Preview](./docs/demo/dotteam-preview.gif)](https://github.com/codingcode1101/DotTeam/raw/main/docs/demo/dotteam-demo.mp4)

<sub>Click the preview above to watch/download the full 720p 23s real-backend demo video (<code>docs/demo/dotteam-demo.mp4</code>, 1.05 MB)</sub>

</div>

---

## Why DotTeam?

Most multi-agent demos are either stateless prompt wrappers or frontend-only mocks. **DotTeam** turns the core reliability patterns of a personal AI coordinator into verifiable backend state machines and SQLite constraints — no prompt-only "please don't do X" guardrails:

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

## Key Features (中文速览)

- **Native Function-Calling Dual-Mode Loop**：标准 OpenAI `tools` 多轮工具调用协议（`messages → tool_calls → tool_call_id → messages`），可在 `#/settings` 填入任意 OpenAI 兼容 API（DeepSeek / 智谱 GLM / 通义千问 / OpenAI）实时运行，留空自动切换同协议确定性 Mock 引擎。
- **Pi-style Durable Checkpoints & Crash Recovery**：会话级单写者锁、`Idempotency-Key` 幂等防重与参数篡改 `409` 拦截；启动期与手动 **Crash Recovery 扫描器**（只读断点自动续跑、外部写窗口崩溃自动冻结为 `ambiguous_frozen` 防重入）。
- **Workspace Memory v2**：物理工作区隔离 + SQLite **FTS5** 全文检索 + 原子 SQL **CAS 乐观锁**（`HTTP 409 revision_conflict` 保护用户未保存草稿）+ **Tombstone 软删审计链** + **跨工作区版本绑定授权**（源条目一旦修订或删除，旧授权立刻变为 `STALE_INVALIDATED` 自动退出召回）。
- **Call Intent Parameter-Bound Approval & Multi-Agent Dual-Audit**：高危写操作按 Canonical JSON 计算 `params_sha256`，篡改/重放均 `409` 拦截；群聊支持步数预算上限（`429`）、待审批挂起让槽（`409`）与零写权限独立质检官（`VERIFIED_PASS`）双审。
- **Complete Interactive Workbench UI**：三栏深浅色工作台、`⌘K / Ctrl+K` 全局命令面板、`+` 动态新建隔离智能体/群聊、6 档故障注入演练台、`#/runs` 检查点与冻结对账账本、`#/evals` 回归评测消融对比、`#/work` 持续目标与 Cron 例行任务。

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

Open **http://127.0.0.1:8090** in your browser. Press `Ctrl+K` / `⌘K` for the command palette, or use the top bar button to reset the SQLite seed database at any time.

### Run Tests & Offline Benchmarks

```bash
# Run all 18 end-to-end tests
uv run pytest -v

# Reproduce the 6-case clean-snapshot benchmark report
uv run python evals/run_evals.py
```

---

## Project Layout

```text
.
├── backend/
│   ├── main.py              # FastAPI routes, SSE streaming, startup Crash Recovery
│   ├── db.py                # SQLite WAL + FTS5 schema & seed data
│   ├── services.py          # Memory v2 (CAS/Tombstone/Grants), Call Intent, Groups, Goals
│   ├── durable_runtime.py   # Multi-turn Function-Calling loop, 4-tier recovery, Crash Scanner
│   ├── llm_provider.py      # OpenAI-compatible Live provider + ScriptedMockToolModel
│   ├── context_engine.py    # Head/tail artifact offload & <conversation-summary> compaction
│   ├── observability.py     # Byte-capped non-blocking trace spans with timeout fuse
│   └── evals_runner.py      # Isolated temp-SQLite regression benchmark runner
├── frontend/
│   ├── index.html           # Workbench shell
│   ├── styles.css           # Light/Dark design tokens & responsive layout
│   ├── views_v4.js          # SVG avatars, ⌘K palette, create modal, Goals/Settings/Grants UI
│   └── app.js               # Hash routing, SSE frame parser, fault drills & state binding
├── evals/
│   ├── run_evals.py         # CLI benchmark reproducer
│   └── BENCHMARK_REPORT.md  # Verified offline benchmark output
├── tests/
│   └── test_workbench.py    # 18 end-to-end automated tests
├── ARCHITECTURE.md          # State machine diagrams & engineering invariants
├── .github/workflows/ci.yml # GitHub Actions CI (Python 3.12 & 3.13)
├── .env.example
└── LICENSE                  # MIT
```

---

## Scope, Boundaries & Attribution

- **Offline vs. Live verification**: The 18 automated tests and 6/6 benchmark metrics run deterministically against local temporary SQLite snapshots and the protocol-identical `ScriptedMockToolModel`. Live OpenAI-compatible `/chat/completions` Function Calling is implemented and configurable via `.env` or `#/settings` (`API Key` stays in process memory only), and is not exercised in CI to keep builds credential-free and reproducible.
- **Inspiration**: Architectural concepts (durable checkpoints, zero-memory approval suspension, workspace-isolated CAS memory, controlled multi-agent handoff budgets, and non-blocking telemetry fuses) were studied from the public **OpenDot** design demo and re-implemented cleanly from scratch in Python / FastAPI / SQLite as an independent engineering portfolio project.

## License

[MIT](./LICENSE) © 2026 Leo (Junwei Liu)
