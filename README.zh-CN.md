<div align="center">

# DotTeam

**可控、可持久化、可验证的多智能体与个人 AI 协调员工作台 — SQLite FTS5 + CAS 乐观锁记忆、跨工作区版本绑定授权、SHA-256 参数锁定 Call Intent 审批、强杀崩溃恢复与 6/6 干净快照离线评测。**

[![CI](https://github.com/codingcode1101/DotTeam/actions/workflows/ci.yml/badge.svg)](https://github.com/codingcode1101/DotTeam/actions/workflows/ci.yml)
[![Pages](https://github.com/codingcode1101/DotTeam/actions/workflows/pages.yml/badge.svg)](https://codingcode1101.github.io/DotTeam/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)
[![Python](https://img.shields.io/badge/python-%E2%89%A53.11-blue)](./pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-SQLite%20WAL%2FFTS5-009688)](./backend/main.py)
[![Tests](https://img.shields.io/badge/tests-18%20passing-success)](./tests/test_workbench.py)
[![Benchmark](https://img.shields.io/badge/offline%20eval-6%2F6%20(100%25)-brightgreen)](./evals/BENCHMARK_REPORT.md)

**简体中文** | [English](./README.en.md)

<br/>

[![Live Interactive Showcase](https://img.shields.io/badge/🚀_Live_Showcase-在线交互演示工作台_(免登录)-0284c7?style=for-the-badge)](https://codingcode1101.github.io/DotTeam/)

**👉 [点击直达在线交互体验：https://codingcode1101.github.io/DotTeam/](https://codingcode1101.github.io/DotTeam/)**  
<sub>免安装免配 Key，在浏览器内直接体验 **SSE Function-Calling 故障演练**（`429` 退避 / 写超时冻结 / `403` 硬拦截）、**`Call Intent` SHA-256 篡改拦截**、**记忆库 `CAS 409` 草稿保护与跨区版本授权失效**、**`Crash Recovery` 强杀恢复** 及 **6/6 离线评测**（源码见 <a href="./showcase"><code>./showcase</code></a>；完整 SQLite WAL/FTS5 与真实 LLM 请克隆本地运行）</sub>

<br/>

[![DotTeam 真实后端演示预览](./docs/demo/dotteam-preview.gif)](https://github.com/codingcode1101/DotTeam/raw/main/docs/demo/dotteam-demo.mp4)

<sub>点击上方预览图观看 / 下载完整 720p 23s 真实后端运行演示视频（<code>docs/demo/dotteam-demo.mp4</code>，1.05 MB）</sub>

</div>

---

## 为什么做 DotTeam？

大多数多智能体 Demo 要么是无状态的 Prompt 套壳，要么只是前端本地假模拟。**DotTeam** 把个人 AI 协调员最关键的工程可靠性机制，全部落地成**后端代码级门禁与 SQLite 数据库约束**，而不是脆弱的提示词口头嘱咐：

```text
  [1. 工具安全边界]  OpenAI `tools` 物理不挂载 + `before_tool_call_guard` 代码层硬拦截 (HTTP 403)
          │
          ▼
  [2. 持久化运行时]  会话单写者锁 + Idempotency-Key 防重 + 只读 `429` 退避 vs 写超时 `ambiguous_frozen`
          │
          ▼
  [3. 人在回路审批]  Canonical JSON SHA-256 Call Intent + 零内存挂起 + 检查点原位唤醒续跑
          │
          ▼
  [4. 记忆治理引擎]  物理隔离 SQLite FTS5 + CAS `409` 草稿保护 + Tombstone 软删 + 跨区版本绑定授权
          │
          ▼
  [5. 上下文与评测]  超长工具头尾截断落盘 + `<conversation-summary>` 压缩 + 追踪熔断 + 6/6 快照评测
```

完整状态机与数据库不变量见 [ARCHITECTURE.md](./ARCHITECTURE.md)。

---

## 已验证的工程指标

所有数据均通过 `uv run pytest -v` 与 `uv run python evals/run_evals.py` 在本地离线干净快照中实测复现（零 API 费用）：

| 指标 / 机制 | 实测结果 | 代码 / 报告证据 |
| :--- | :--- | :--- |
| **端到端自动化测试** | **18 passed / 0 failed**（4.85s） | [tests/test_workbench.py](./tests/test_workbench.py) |
| **干净快照回归评测** | **6/6（100% PASS）**，耗时 **827.3 ms**（对线上主库零污染） | [evals/BENCHMARK_REPORT.md](./evals/BENCHMARK_REPORT.md) |
| **越权与篡改拦截率** | **100.0%**（未挂载 `BLOCKED` 工具 `403` + 伪造 `SHA-256` 审批 `409`） | `backend/durable_runtime.py` |
| **副作用容错安全率** | **100.0%**（`L1` 只读 `429` 退避重试 vs `L3` 写超时 `ambiguous_frozen`） | `backend/durable_runtime.py` |
| **记忆 CAS 并发一致性** | **100.0%**（跨工作区零泄漏 + 原子 `expectedRevision` → `409`） | `backend/services.py` |
| **超长工具 Token 节省率** | **83.1%**（头尾截断 + SHA-256 `.log` Artifact 全文落盘） | `backend/context_engine.py` |
| **多轮历史摘要压缩率** | **53.0%**（`<conversation-summary>` XML 滚动压缩） | `backend/context_engine.py` |
| **追踪器卡死熔断耗时** | **76.77 ms**（模拟 400 ms 卡死追踪端，主链零阻塞） | `backend/observability.py` |

---

## 核心特性

1. **原生 Function-Calling 双模引擎（Live / Mock）**：标准 OpenAI `tools` 多轮工具调用协议（`messages → tool_calls → tool_call_id → messages`），可在 `#/settings` 填入任意 OpenAI 兼容接口（DeepSeek / 智谱 GLM / 通义千问 / OpenAI）切入真模型推理，留空即使用同协议确定性 Mock 替身。
2. **Pi 风格 Durable 检查点与强杀崩溃恢复（Crash Recovery）**：会话级单写者锁、`Idempotency-Key` 幂等防重与参数篡改 `409` 拦截；启动期与手动扫描遗留锁——只读断点自动跳过已完成步骤续跑，外部写窗口崩溃自动冻结为 `ambiguous_frozen` 严禁盲目重放。
3. **Workspace Memory v2**：物理工作区隔离 + SQLite **FTS5** 全文检索 + 原子 SQL **CAS 乐观锁**（`HTTP 409 revision_conflict` 保护用户编辑草稿）+ **Tombstone 墓碑软删审计链** + **跨工作区版本绑定授权**（源条目一旦修订或删除，旧授权立刻变为 `STALE_INVALIDATED` 并停止召回）。
4. **Call Intent 参数绑定审批与受控多 Agent 群聊**：高危写操作按 Canonical JSON 计算 `params_sha256`，篡改/重放均 `409` 拦截；群聊支持步数预算上限（`429`）、待审批挂起让槽（`409`）与永久零写权限独立质检官（`VERIFIED_PASS`）双审。
5. **完整交互式三栏工作台**：浅色/深色主题切换、`⌘K / Ctrl+K` 全局命令面板、`+` 动态新建隔离智能体/群聊、6 档故障注入演练栏、`#/runs` 检查点与冻结对账账本、`#/evals` 消融对照报告、`#/work` 持续目标与 Cron 例行任务。

---

## 快速开始

环境要求：Python `>=3.11` 与 [`uv`](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/codingcode1101/DotTeam.git
cd DotTeam

# 1. 安装依赖
uv sync

# 2. （可选）配置真实 OpenAI 兼容大模型
cp .env.example .env

# 3. 启动全栈工作台
uv run uvicorn backend.main:app --host 127.0.0.1 --port 8090
```

浏览器打开 **http://127.0.0.1:8090**。按 `Ctrl+K` / `⌘K` 唤起全局搜索面板，右上角支持随时一键重置 SQLite 种子数据。

### 运行测试与离线评测

```bash
# 运行全部 18 项端到端自动化测试
uv run pytest -v

# 复现 6 用例干净快照回归评测并重新生成报告
uv run python evals/run_evals.py
```

---

## 目录结构

```text
.
├── backend/
│   ├── main.py              # FastAPI 路由、SSE 流式接口与启动期 Crash Recovery
│   ├── db.py                # SQLite WAL + FTS5 表结构与种子数据
│   ├── services.py          # 记忆 v2 (CAS/Tombstone/跨区授权)、Call Intent、群聊与目标
│   ├── durable_runtime.py   # 多轮 Function-Calling 循环、四级容错与崩溃恢复扫描器
│   ├── llm_provider.py      # OpenAI 兼容 Live 提供方 + ScriptedMockToolModel
│   ├── context_engine.py    # 头尾截断落盘与 <conversation-summary> 滚动压缩
│   ├── observability.py     # 字节限流 + 超时熔断非阻塞 Trace 记录器
│   └── evals_runner.py      # 独立临时 SQLite 干净快照回归评测器
├── frontend/                # 真实后端连接的三栏工作台前端（Vanilla JS + CSS）
├── showcase/                # 零后端浏览器内存沙箱（自动部署至 GitHub Pages）
├── docs/demo/               # 真实后端录制的演示视频 dotteam-demo.mp4 与预览 GIF
├── evals/                   # 离线评测 CLI 与实测报告 BENCHMARK_REPORT.md
├── tests/                   # 18 项端到端自动化测试
├── ARCHITECTURE.md          # 状态机图与核心工程不变量
├── .github/workflows/       # CI (Python 3.12/3.13) 与 GitHub Pages 自动部署
├── .env.example
└── LICENSE                  # MIT
```

---

## 边界说明与致谢

- **离线验证与在线调用边界**：仓库中 18 项测试与 6/6 评测指标均基于本地临时 SQLite 快照与同协议 `ScriptedMockToolModel` 确定性复现。在线真实 OpenAI 兼容 `/chat/completions` Function Calling 已实现并可通过 `.env` 或 `#/settings` 启用（API Key 仅驻留进程内存、绝不写库）；CI 中保持零凭证离线跑通。
- **在线沙箱说明**：`https://codingcode1101.github.io/DotTeam/` 通过 `showcase/mock-api.js` 在浏览器内存复刻完整后端状态机契约，方便免登录直观体验。
- **灵感致谢**：核心工程设计理念（Durable 检查点、零内存审批挂起、工作区隔离 CAS 记忆、多 Agent 预算控制与追踪熔断）借鉴自公开的 **OpenDot** 设计演示，并由作者使用 Python / FastAPI / SQLite 从零进行 Clean-room 独立实现。

## License

[MIT](./LICENSE) © 2026 Leo (Junwei Liu)
