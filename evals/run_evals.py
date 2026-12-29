"""CLI entrypoint to run clean-snapshot regression evals and optionally regenerate BENCHMARK_REPORT.md."""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import os


def format_markdown_report(report: dict) -> str:
    m = report["metrics"]
    lines = [
        "# DotTeam Offline Benchmark Report",
        "",
        f"- **Suite**: `{report['suiteName']}`",
        f"- **Pass Rate**: **{report['passedCases']}/{report['totalCases']} ({report['passRate']}%)**",
        f"- **Total Duration**: `{report['durationMs']} ms`",
        f"- **Generated At**: `{report['createdAt']}`",
        "- **Isolation**: Executed inside a disposable temporary SQLite snapshot (zero mutation to live workspace DB)",
        "",
        "> Reproduce locally via `uv run python evals/run_evals.py` (zero API key / zero token cost).",
        "",
        "## Headline Metrics",
        "",
        "| Metric | Measured Value |",
        "| :--- | :--- |",
        f"| Security & Tamper Block Rate | **{m['securityBlockRate']}%** |",
        f"| Side-Effect Safety Rate | **{m['sideEffectSafetyRate']}%** |",
        f"| Memory CAS Consistency | **{m['memoryCasConsistency']}%** |",
        f"| Oversized Tool Token Reduction | **{m['toolTokenReductionPct']}%** |",
        f"| Multi-Turn History Compression | **{m['historyTokenReductionPct']}%** |",
        f"| Hanging Telemetry Fuse Bypass Latency | **{m['traceFuseElapsedMs']} ms** (400 ms simulated hang) |",
        "",
        "## Ablation Comparison (Naive Baseline vs. DotTeam Guarded Harness)",
        "",
        "| Dimension | Naive Baseline | DotTeam Guarded Harness |",
        "| :--- | :--- | :--- |",
    ]
    for row in report["ablationComparison"]:
        lines.append(f"| **{row['metric']}** | {row['naiveBaseline']} | {row['guardedHarness']} |")

    lines.extend([
        "",
        "## Case-by-Case Results",
        "",
        "| Case ID | Dimension | Title | Status | Latency | Evidence |",
        "| :--- | :--- | :--- | :--- | ---: | :--- |",
    ])
    for c in report["cases"]:
        status = "PASS" if c["passed"] else "FAIL"
        lines.append(
            f"| `{c['caseId']}` | {c['dimension']} | {c['title']} | **{status}** | `{c['latencyMs']} ms` | `{c['evidence']}` |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run DotTeam clean-snapshot regression evals")
    parser.add_argument("--no-write", action="store_true", help="Do not overwrite evals/BENCHMARK_REPORT.md")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="dotteam_bench_main_") as tmp_dir:
        tmp_db = Path(tmp_dir) / "bench_ledger.db"
        os.environ["WORKBENCH_DB_PATH"] = str(tmp_db)

        from backend.db import init_and_seed_db
        from backend.evals_runner import run_isolated_regression_evals

        init_and_seed_db(tmp_db, force_reset=True)
        report = run_isolated_regression_evals()

    md = format_markdown_report(report)
    if not args.no_write:
        out_path = ROOT / "evals" / "BENCHMARK_REPORT.md"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
        print(f"Wrote {out_path}")

    print(
        f"EVAL_SUMMARY: {report['passedCases']}/{report['totalCases']} "
        f"({report['passRate']}%) in {report['durationMs']} ms | metrics={report['metrics']}"
    )
    return 0 if report["passedCases"] == report["totalCases"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
