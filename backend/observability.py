"""Non-Blocking Observability Trace Collector with Byte-Cap & Timeout Fuse (v0.3).

Mirrors OpenDot Plane 4: "OTel / Langfuse（字节限流 + 3s 熔断零阻塞）":
1. Byte-caps oversized span attribute JSON payloads (max_payload_bytes) to prevent telemetry OOM.
2. Wraps external trace export in a strict wall-clock fuse deadline (default 3000ms, configurable).
3. Trips an in-memory Circuit Breaker when external export times out or errors, ensuring
   telemetry outages NEVER block or crash the main Agent Run execution path!
"""

from __future__ import annotations

import concurrent.futures
import json
import time
import uuid
from typing import Any

from .db import get_conn, now_iso


class TelemetryCircuitBreaker:
    def __init__(self, failure_threshold: int = 1, cooldown_sec: float = 15.0) -> None:
        self.failure_threshold = failure_threshold
        self.cooldown_sec = cooldown_sec
        self.consecutive_failures = 0
        self.tripped_until = 0.0

    def is_open(self) -> bool:
        return time.monotonic() < self.tripped_until

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.tripped_until = 0.0

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.failure_threshold:
            self.tripped_until = time.monotonic() + self.cooldown_sec

    def reset(self) -> None:
        self.consecutive_failures = 0
        self.tripped_until = 0.0


GLOBAL_TRACE_FUSE = TelemetryCircuitBreaker(failure_threshold=1, cooldown_sec=10.0)


def _simulated_external_exporter(payload_bytes: bytes, simulate_hang_ms: float) -> str:
    if simulate_hang_ms > 0:
        time.sleep(simulate_hang_ms / 1000.0)
    return f"exported:{len(payload_bytes)}B"


def record_nonblocking_trace_span(
    run_id: str,
    span_name: str,
    attributes: dict[str, Any],
    max_payload_bytes: int = 1536,
    fuse_timeout_ms: float = 3000.0,
    simulate_exporter_hang_ms: float = 0.0,
) -> dict[str, Any]:
    """Records a trace span with byte-capping and strict timeout fuse isolation."""
    t0 = time.perf_counter()
    raw_json = json.dumps(attributes, ensure_ascii=False)
    raw_bytes = raw_json.encode("utf-8")
    total_len = len(raw_bytes)
    truncated_bytes = 0

    if total_len > max_payload_bytes:
        capped_str = raw_bytes[: max_payload_bytes - 64].decode("utf-8", errors="ignore")
        truncated_bytes = total_len - len(capped_str.encode("utf-8"))
        stored_json = json.dumps(
            {
                "_byteCapped": True,
                "_originalBytes": total_len,
                "_truncatedBytes": truncated_bytes,
                "preview": capped_str,
            },
            ensure_ascii=False,
        )
    else:
        stored_json = raw_json

    stored_bytes = stored_json.encode("utf-8")

    # Non-blocking export guarded by circuit breaker + wall-clock fuse
    if GLOBAL_TRACE_FUSE.is_open():
        exporter_status = "circuit_open_fast_bypass"
    else:
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        future = executor.submit(_simulated_external_exporter, stored_bytes, simulate_exporter_hang_ms)
        try:
            future.result(timeout=max(0.02, fuse_timeout_ms / 1000.0))
            GLOBAL_TRACE_FUSE.record_success()
            exporter_status = "exported_ok"
        except concurrent.futures.TimeoutError:
            GLOBAL_TRACE_FUSE.record_failure()
            exporter_status = "degraded_fuse_tripped"
        except Exception:
            GLOBAL_TRACE_FUSE.record_failure()
            exporter_status = "degraded_exporter_error"
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    span_id = f"spn-{uuid.uuid4().hex[:10]}"

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO trace_spans (
                span_id, run_id, span_name, duration_ms, payload_bytes,
                truncated_bytes, exporter_status, attributes_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                span_id,
                run_id,
                span_name,
                elapsed_ms,
                len(stored_bytes),
                truncated_bytes,
                exporter_status,
                stored_json,
                now_iso(),
            ),
        )

    return {
        "spanId": span_id,
        "runId": run_id,
        "spanName": span_name,
        "durationMs": elapsed_ms,
        "payloadBytes": len(stored_bytes),
        "truncatedBytes": truncated_bytes,
        "exporterStatus": exporter_status,
        "circuitOpen": GLOBAL_TRACE_FUSE.is_open(),
    }


def list_trace_spans(limit: int = 30) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM trace_spans ORDER BY rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {
            "spanId": r["span_id"],
            "runId": r["run_id"],
            "spanName": r["span_name"],
            "durationMs": r["duration_ms"],
            "payloadBytes": r["payload_bytes"],
            "truncatedBytes": r["truncated_bytes"],
            "exporterStatus": r["exporter_status"],
            "createdAt": r["created_at"],
        }
        for r in rows
    ]
