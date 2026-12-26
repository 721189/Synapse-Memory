import logging
import json
import math
import re
import time
from typing import Dict, Any
from functools import wraps

# Structured Logger Setup
logger = logging.getLogger("SynapseObservability")

_SAFE_LABEL = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
# Structured events may contain only bounded numeric measurements and an
# exception class label. Identifiers, tenant labels, reasons, prompts, content,
# provider responses, and arbitrary caller-defined strings are not log fields.
_SAFE_NUMERIC_DETAIL_FIELDS = frozenset({
    "duration_ms",
    "old_confidence",
    "new_confidence",
})
_SAFE_EVENT_NAMES = frozenset({
    "memory_deduplication",
    "st_embed",
    "gemini_embed",
    "ingest_memory",
    "provider_request",
    "successful_operation",
})
_SAFE_STATUS_NAMES = frozenset({
    "SUCCESS",
    "FAILURE",
    "REJECTED_RECORDED",
    "MERGE_MARK_FAILED",
    "MERGED_PRESERVED",
    "UNKNOWN",
})


def _safe_label(value: Any, fallback: str) -> str:
    return value if isinstance(value, str) and _SAFE_LABEL.fullmatch(value) else fallback


def _safe_event_details(details: Any) -> Dict[str, Any]:
    if not isinstance(details, dict):
        return {}
    safe: Dict[str, Any] = {}
    for key, value in details.items():
        if key == "error_type":
            if isinstance(value, str) and _SAFE_LABEL.fullmatch(value):
                safe[key] = value
            continue
        if key not in _SAFE_NUMERIC_DETAIL_FIELDS:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        try:
            if math.isfinite(value) and abs(value) <= 1e15:
                safe[key] = value
        except (OverflowError, TypeError, ValueError):
            continue
    return safe


def log_event(event_name: str, status: str, details: Dict[str, Any], level: int = logging.INFO):
    """Log a privacy-minimized structured event.

    The details mapping is treated as untrusted input. Only explicitly approved
    numeric measurements and a bounded exception type label are serialized;
    free-form strings and identifiers are discarded.
    """
    log_record = {
        "event": event_name if isinstance(event_name, str) and event_name in _SAFE_EVENT_NAMES else "unknown",
        "status": status if isinstance(status, str) and status in _SAFE_STATUS_NAMES else "UNKNOWN",
        "timestamp": time.time(),
        "details": _safe_event_details(details),
    }
    logger.log(level, json.dumps(log_record, allow_nan=False))


def instrument_operation(operation_name: str):
    """Decorate an operation with duration and privacy-safe failure telemetry.

    Exception messages are deliberately excluded: provider and database errors
    can embed prompts, credentials, request bodies, or other sensitive values.
    """
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            start = time.perf_counter()
            try:
                result = func(*args, **kwargs)
                log_event(operation_name, "SUCCESS", {"duration_ms": (time.perf_counter() - start) * 1000})
                return result
            except Exception as exc:
                log_event(
                    operation_name,
                    "FAILURE",
                    {
                        "error_type": type(exc).__name__,
                        "duration_ms": (time.perf_counter() - start) * 1000,
                    },
                    level=logging.ERROR,
                )
                # Preserve the original exception and traceback for callers.
                raise
        return wrapper
    return decorator


class MetricsCollector:
    """Simple in-memory metrics collector."""
    def __init__(self):
        self.metrics: Dict[str, float] = {}

    def increment(self, metric_name: str, value: float = 1.0):
        self.metrics[metric_name] = self.metrics.get(metric_name, 0.0) + value

    def get_metrics(self) -> Dict[str, float]:
        return self.metrics


def log_exception_summary(
    target_logger: logging.Logger,
    message: str,
    exc: BaseException,
    level: int = logging.ERROR,
) -> None:
    """Log an operational failure without serializing exception content.

    Provider, database, and transport exceptions may contain credentials,
    request bodies, prompts, or other sensitive values. Keep this diagnostic
    limited to an authored message and the exception class name; deliberately
    do not attach exception info or format the exception itself.
    """
    target_logger.log(level, "%s (error_type=%s)", message, type(exc).__name__)
