"""Static security contract for the Node gateway's tenant-facing telemetry surface.

The gateway currently has no tenant-bound durable telemetry store. Until one is
implemented, it must not retain raw prompts in process-global state or expose
global request telemetry alongside tenant-scoped memories.
"""
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
GATEWAY_SOURCE = (REPOSITORY_ROOT / "server.ts").read_text(encoding="utf-8")


def test_gateway_does_not_retain_or_expose_process_global_prompt_telemetry():
    assert "telemetryLogs" not in GATEWAY_SOURCE
    assert "query: prompt" not in GATEWAY_SOURCE
    assert "telemetry: telemetryLogs" not in GATEWAY_SOURCE


def test_gateway_marks_unavailable_tenant_metrics_as_unavailable():
    assert "avgRetrievalLatencyMs: null" in GATEWAY_SOURCE
    assert "totalTokenSavings: null" in GATEWAY_SOURCE
