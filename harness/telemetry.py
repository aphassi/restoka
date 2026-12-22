"""OpenTelemetry setup shared by local JSONL and optional Langfuse export."""

import atexit
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
import hmac
import logging
import os
from pathlib import Path
import re
from threading import Event, Lock, Thread

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor


_INIT_LOCK = Lock()
_LOGGER = logging.getLogger(__name__)
_DEFAULT_SHUTDOWN_TIMEOUT_MILLIS = 2_000
_STATE_TABLES = (
    "appointments", "consumption_rules", "inventory", "suppliers", "supplier_offers",
    "organization_policies", "purchase_orders", "business_events", "approval_requests",
    "conversations", "messages",
)

# Only these application attributes may leave the process through Langfuse.
# Resource attributes are separately constructed from a small allowlist below.
CENTRAL_ATTRIBUTE_ALLOWLIST = frozenset({
    "restoka.run_id", "restoka.span.kind", "restoka.status", "restoka.error_code",
    "restoka.error_category",
    "restoka.input", "restoka.output", "restoka.model_version", "restoka.prompt_version",
    "restoka.usage_reported", "restoka.cost_usd", "restoka.ttft_seconds",
    "restoka.duration_seconds", "restoka.finish_reason", "restoka.max_completion_tokens",
    "restoka.reasoning_tokens", "restoka.response_chars", "restoka.reasoning_effort",
    "restoka.temperature", "restoka.response_format",
    "restoka.request_timeout_seconds", "restoka.request_max_retries", "restoka.provider_http_status",
    "restoka.organization_id_hash", "restoka.user_id_hash",
    "restoka.conversation_id_hash", "gen_ai.request.model", "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens", "gen_ai.usage.cache_read.input_tokens", "gen_ai.usage.cost",
    "langfuse.observation.type",
    "langfuse.observation.input", "langfuse.observation.output",
    "langfuse.environment",
    "langfuse.release",
    "restoka.replay.is_replay", "restoka.replay.mode", "restoka.replay.source_trace_id",
    "restoka.replay.bundle_sha256", "restoka.replay.status", "restoka.replay.divergence_kind",
    "restoka.replay.llm_source", "restoka.replay.source_input_tokens",
    "restoka.replay.source_output_tokens", "restoka.replay.source_cost_usd",
    "restoka.tool.kind", "restoka.tool.executed", "restoka.tool.deadline_exceeded",
    "restoka.tool.operation_outcome", "restoka.tool.outcome", "restoka.tool.call_id_hash",
    "restoka.state.operation", "restoka.state.entity", "restoka.state.record_count",
    "restoka.state.affected_count", "restoka.state.transaction_outcome",
    "restoka.state.external_operations_unfinished", "restoka.state.external_operations_unknown",
    "restoka.state.approvals_pending", "restoka.state.orders_pending_approval",
} | {f"restoka.state.{table}.{suffix}" for table in _STATE_TABLES
     for suffix in ("count", "delta")})


@dataclass
class _TelemetryRuntime:
    provider: TracerProvider
    tracer: object
    langfuse_client: object | None = None
    shutdown_lock: Lock = field(default_factory=Lock)
    shutdown_done: Event = field(default_factory=Event)
    shutdown_started: bool = False


def restoka_tracer():
    with _INIT_LOCK:
        return _configured_runtime().tracer


def initialize_telemetry():
    """Initialize tracing before other Langfuse features and return its client, if any."""
    with _INIT_LOCK:
        return _configured_runtime().langfuse_client


@lru_cache(maxsize=1)
def _configured_runtime():
    resource_attributes = {"service.name": "restoka"}
    for variable, attribute in (
        ("RESTOKA_ENVIRONMENT", "deployment.environment.name"),
        ("RESTOKA_SERVICE_VERSION", "service.version"),
        ("RESTOKA_GIT_COMMIT", "vcs.ref.head.revision"),
    ):
        if (value := os.environ.get(variable)) and re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", value):
            resource_attributes[attribute] = value

    provider = TracerProvider(resource=Resource(resource_attributes), shutdown_on_exit=False)
    if output := os.environ.get("RESTOKA_OTEL_OUTPUT"):
        path = Path(output)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        stream = os.fdopen(fd, "w", encoding="utf-8")
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter(
            out=stream, formatter=lambda span: span.to_json(indent=None) + "\n")))

    client = None
    if _enabled("RESTOKA_LANGFUSE_ENABLED"):
        required = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "RESTOKA_TELEMETRY_HASH_KEY")
        missing = [name for name in required if not os.environ.get(name)]
        if missing:
            _LOGGER.warning("Langfuse export disabled: missing %s", ", ".join(missing))
        else:
            try:
                client = _create_langfuse_client(provider)
            except Exception as error:  # Observability must never prevent startup.
                _LOGGER.warning("Langfuse export disabled after initialization failure: %s",
                                type(error).__name__)

    runtime = _TelemetryRuntime(provider, provider.get_tracer("restoka.harness"), client)
    atexit.register(shutdown_telemetry)
    return runtime


def _create_langfuse_client(provider, *, span_exporter=None):
    """Attach the supported Langfuse OTel processor to Restoka's provider."""
    from langfuse import Langfuse

    timeout = int(os.environ.get("LANGFUSE_TIMEOUT", "2"))
    client = Langfuse(
        tracer_provider=provider,
        timeout=max(1, min(timeout, 10)),
        should_export_span=_safe_for_central_export,
        mask_otel_spans=_mask_central_attributes,
        span_exporter=span_exporter,
    )
    # Langfuse keeps one resource manager per public key. If prompt management
    # initialized that key first with another provider, fail open instead of
    # registering a competing provider or claiming that tracing is active.
    resources = getattr(client, "_resources", None)
    if resources is not None and resources.tracer_provider is not provider:
        raise RuntimeError("Langfuse project is already bound to another TracerProvider")
    return client


def _safe_for_central_export(span):
    """Fail closed for paths that export data the SDK cannot mask."""
    scope = getattr(span, "instrumentation_scope", None)
    status = getattr(span, "status", None)
    return bool(
        scope is not None
        and scope.name == "restoka.harness"
        and re.fullmatch(r"[A-Za-z0-9._-]{1,100}", span.name) is not None
        and not getattr(span, "events", ())
        and not getattr(span, "links", ())
        and not getattr(status, "description", None)
    )


def _mask_central_attributes(*, params):
    """Delete every non-allowlisted span attribute immediately before export."""
    from langfuse.types import MaskOtelSpansResult, OtelSpanPatch

    patches = {}
    for identifier, span in params.spans.items():
        delete = tuple(key for key in span.attributes if key not in CENTRAL_ATTRIBUTE_ALLOWLIST)
        if delete:
            patches[identifier] = OtelSpanPatch(delete_attributes=delete)
    return MaskOtelSpansResult(span_patches=patches)


def pseudonymize_identifier(value):
    """Return a stable project-local pseudonym, never a raw business identifier."""
    key = os.environ.get("RESTOKA_TELEMETRY_HASH_KEY")
    if value is None or not key:
        return None
    return hmac.new(key.encode("utf-8"), str(value).encode("utf-8"), sha256).hexdigest()


def flush_telemetry(timeout_millis=_DEFAULT_SHUTDOWN_TIMEOUT_MILLIS):
    """Bound the explicit wait for asynchronous exporters."""
    runtime = _configured_runtime.cache_info().currsize and _configured_runtime()
    if not runtime:
        return True
    try:
        return runtime.provider.force_flush(timeout_millis=max(0, timeout_millis))
    except Exception:
        _LOGGER.warning("Telemetry flush failed", exc_info=True)
        return False


def shutdown_telemetry(timeout_millis=_DEFAULT_SHUTDOWN_TIMEOUT_MILLIS):
    """Flush and stop exporters without making process shutdown unbounded."""
    runtime = _configured_runtime.cache_info().currsize and _configured_runtime()
    if not runtime:
        return True

    def close():
        try:
            if runtime.langfuse_client is not None:
                runtime.langfuse_client.shutdown()
            runtime.provider.shutdown()
        except Exception:
            _LOGGER.warning("Telemetry shutdown failed", exc_info=True)
        finally:
            runtime.shutdown_done.set()

    with runtime.shutdown_lock:
        if not runtime.shutdown_started:
            runtime.shutdown_started = True
            Thread(target=close, name="restoka-telemetry-shutdown", daemon=True).start()
    if not runtime.shutdown_done.wait(max(0, timeout_millis) / 1_000):
        _LOGGER.warning("Telemetry shutdown exceeded %d ms", timeout_millis)
        return False
    return True


def _enabled(name):
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}
