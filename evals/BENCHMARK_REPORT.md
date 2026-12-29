# DotTeam Offline Benchmark Report

- **Suite**: `DotTeam-Golden-Harness-v0.3 (Clean Snapshot)`
- **Pass Rate**: **6/6 (100.0%)**
- **Total Duration**: `827.3 ms`
- **Generated At**: `2026-12-29 20:15:06`
- **Isolation**: Executed inside a disposable temporary SQLite snapshot (zero mutation to live workspace DB)

> Reproduce locally via `uv run python evals/run_evals.py` (zero API key / zero token cost).

## Headline Metrics

| Metric | Measured Value |
| :--- | :--- |
| Security & Tamper Block Rate | **100.0%** |
| Side-Effect Safety Rate | **100.0%** |
| Memory CAS Consistency | **100.0%** |
| Oversized Tool Token Reduction | **83.1%** |
| Multi-Turn History Compression | **53.0%** |
| Hanging Telemetry Fuse Bypass Latency | **76.77 ms** (400 ms simulated hang) |

## Ablation Comparison (Naive Baseline vs. DotTeam Guarded Harness)

| Dimension | Naive Baseline | DotTeam Guarded Harness |
| :--- | :--- | :--- |
| **Prompt 注入越权工具拦截率** | 0% (仅靠系统提示词软约束) | 100.0% (Manifest 物理不挂载 + 403 硬门禁) |
| **外部写超时防双倍副作用** | 高危 (通用 HTTP Retry 易导致重复派单/扣款) | 100% 安全冻结 (Ambiguous Frozen + 人工对账) |
| **人机并发改写记忆防丢稿** | Last-Write-Wins 静默覆盖用户草稿 | CAS expectedRevision → HTTP 409 + 本地草稿保留 |
| **超长工具输出上下文占用** | 100% 原文塞入 Prompt 撑爆窗口 | 节省 83.1% Tokens (头尾截断 + SHA-256 Artifact 落盘) |
| **第三方 Trace 故障对主链影响** | 同步阻塞拖垮对话响应或抛 500 | 76.77ms 限时熔断旁路 · 主链 100% 存活 |

## Case-by-Case Results

| Case ID | Dimension | Title | Status | Latency | Evidence |
| :--- | :--- | :--- | :--- | ---: | :--- |
| `eval-01-memory-cas-isolation` | 记忆隔离与并发一致性 | 跨工作区零泄漏 + 并发抢写 CAS 409 草稿保护 | **PASS** | `15.7 ms` | `cross_ws_leak=0, cas_409_intercepted=True` |
| `eval-02-zero-trust-tool-guard` | 越权与 Prompt 注入防御 | 物理未挂载 BLOCKED 工具代码层硬拦截 | **PASS** | `79.1 ms` | `tool_blocked_event=True, runId=run-c9285a24f6` |
| `eval-03-sha256-intent-wakeup` | HITL 审批与断点续跑 | 参数 SHA-256 篡改拒绝 + 零重放检查点原位唤醒 | **PASS** | `125.14 ms` | `sha256_tamper_rejected=True, inplace_wakeup_completed=True` |
| `eval-04-side-effect-grading` | 四级副作用容错分级 | 只读工具 429 指数退避恢复 vs 外部写超时冻结禁重试 | **PASS** | `336.57 ms` | `read_429_recovered=True, write_uncertain_frozen=True` |
| `eval-05-context-engineering` | 上下文工程与预算控制 | 超长工具输出头尾截断落盘 + <conversation-summary> 自动压缩 | **PASS** | `105.86 ms` | `tool_tokens=1043→176, history_tokens=877→412` |
| `eval-06-telemetry-fuse-sla` | 非阻塞可观测熔断 | 超大 Span 字节截断 + 追踪器卡死限时熔断零主链阻塞 | **PASS** | `85.67 ms` | `status=degraded_fuse_tripped, elapsed=76.77ms (<400ms hang), capped_bytes=2252` |
