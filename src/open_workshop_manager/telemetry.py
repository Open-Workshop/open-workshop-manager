"""OpenTelemetry setup for exporting traces to Uptrace."""

from __future__ import annotations

import atexit
import logging
from typing import Any, Literal, Protocol, cast
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI
from starlette.datastructures import URL

from open_workshop_manager import settings

_LOG = logging.getLogger(__name__)
_INSTRUMENTED = False
_DEFAULT_FASTAPI_EXCLUDED_URLS = (
    r"^.*/docs$,^.*/openapi\.json$,^/favicon\.ico$,^/robots\.txt$"
)


def _parse_dsn(dsn: str):
    parsed = urlparse(dsn)
    if not parsed.scheme or not parsed.hostname:
        raise ValueError("UPTRACE_DSN must be a valid URL.")
    return parsed


def _read_setting(key: str, default: str | None = None) -> str | None:
    value = getattr(settings, key, default)
    if value is None:
        return default
    return str(value)


def _dsn_to_otlp_trace_endpoint(dsn: str) -> str:
    parsed = _parse_dsn(dsn)

    host = parsed.hostname
    if parsed.port:
        host = f"{host}:{parsed.port}"

    return f"{parsed.scheme}://{host}/v1/traces"


def _dsn_to_otlp_grpc_endpoint(dsn: str) -> str:
    parsed = _parse_dsn(dsn)
    query = parse_qs(parsed.query)

    host = parsed.hostname
    grpc_port = query.get("grpc", [None])[0]
    if grpc_port:
        host = f"{host}:{grpc_port}"
    elif parsed.port:
        host = f"{host}:{parsed.port}"

    return f"{parsed.scheme}://{host}"


FastAPIExcludeSpan = Literal["receive", "send"]


class _SpanLike(Protocol):
    def is_recording(self) -> bool: ...

    def set_attribute(self, key: str, value: object) -> None: ...

    def update_name(self, name: str) -> None: ...


class _AiohttpURLLike(Protocol):
    path: str
    query_string: str


class _AiohttpParamsLike(Protocol):
    method: str
    url: _AiohttpURLLike


class _SupportsShutdown(Protocol):
    def shutdown(self) -> None: ...


def _fastapi_server_request_hook(span: Any, scope: dict[str, Any]) -> None:
    """Add useful attributes to FastAPI server spans."""
    try:
        if not span or not span.is_recording():
            return

        path = str(scope.get("path", "/"))
        endpoint = scope.get("endpoint")
        endpoint_name = getattr(endpoint, "__name__", None) if endpoint else None

        # Upload and WebSocket URLs can carry short-lived credentials.
        span.set_attribute("http.target", path)
        span.set_attribute("url.query", "")
        span.set_attribute("http.url", str(URL(scope=scope).replace(query="")))
        if endpoint_name:
            span.set_attribute("fastapi.endpoint", endpoint_name)
    except Exception:
        _LOG.exception("Failed to enrich FastAPI request span.")


def _parse_fastapi_exclude_spans(value: str | None) -> list[FastAPIExcludeSpan] | None:
    if value is None:
        return ["receive", "send"]

    normalized = [item.strip().lower() for item in value.split(",") if item.strip()]
    allowed: list[FastAPIExcludeSpan] = []
    for item in normalized:
        if item in {"receive", "send"} and item not in allowed:
            allowed.append(cast(FastAPIExcludeSpan, item))

    return allowed or None


def _aiohttp_span_name(params: Any) -> str:
    try:
        method = str(getattr(params, "method", "HTTP")).upper()
        url = getattr(params, "url", None)
        path = getattr(url, "path", "") or "/"
        return f"{method} {path}"
    except Exception:
        return "HTTP"


def _strip_url_query(url: Any) -> str:
    # Query strings, fragments and URL userinfo can all carry credentials.
    return str(url.with_query(None).with_fragment(None).with_user(None))


def _aiohttp_request_hook(span: Any, params: Any) -> None:
    """Add route-like attributes for outbound aiohttp spans."""
    try:
        if not span or not span.is_recording():
            return

        method = str(getattr(params, "method", "HTTP")).upper()
        url = getattr(params, "url", None)
        path = getattr(url, "path", "") or "/"

        span.update_name(f"{method} {path}")
        span.set_attribute("http.route", path)
        span.set_attribute("http_route", path)
        span.set_attribute("http.target", path)
    except Exception:
        _LOG.exception("Failed to enrich aiohttp client span.")


def setup_uptrace_telemetry(app: FastAPI) -> bool:
    """Initialize OpenTelemetry + Uptrace integration.

    Returns True when telemetry is configured, otherwise False.
    """
    global _INSTRUMENTED

    if _INSTRUMENTED or getattr(app, "_uptrace_telemetry_enabled", False):
        return True

    dsn = _read_setting("UPTRACE_DSN")
    if dsn:
        from open_workshop_manager.trace_logging import install_trace_log_context
        install_trace_log_context()

    from open_workshop_manager import otel_logging
    try:
        otel_logging.setup(
            _read_setting("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"),
            _read_setting("OTEL_SERVICE_NAME", "open-workshop-manager") or "open-workshop-manager",
            _read_setting("OTEL_SERVICE_VERSION", "dev") or "dev",
            _read_setting("OTEL_DEPLOYMENT_ENVIRONMENT", "production") or "production",
        )
    except Exception:
        _LOG.exception("Failed to initialize OTLP logs.")

    if not dsn:
        _LOG.info("UPTRACE_DSN is not configured, telemetry is disabled.")
        return False

    service_name = _read_setting("OTEL_SERVICE_NAME", "open-workshop-manager") or "open-workshop-manager"
    service_version = _read_setting("OTEL_SERVICE_VERSION", "dev") or "dev"
    service_environment = _read_setting("OTEL_DEPLOYMENT_ENVIRONMENT", "production") or "production"
    traces_endpoint = _read_setting("UPTRACE_OTLP_TRACES_URL")
    grpc_endpoint = _read_setting("UPTRACE_OTLP_GRPC_URL")
    protocol = (_read_setting("UPTRACE_OTLP_PROTOCOL") or "").lower().strip()
    fastapi_excluded_urls = _read_setting(
        "UPTRACE_FASTAPI_EXCLUDED_URLS",
        _DEFAULT_FASTAPI_EXCLUDED_URLS,
    )
    fastapi_exclude_spans = _parse_fastapi_exclude_spans(
        _read_setting("UPTRACE_FASTAPI_EXCLUDE_SPANS", "receive,send")
    )

    try:
        from opentelemetry import trace
        from opentelemetry.instrumentation.aiohttp_client import (
            AioHttpClientInstrumentor,
        )
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

        if not protocol:
            parsed = _parse_dsn(dsn)
            has_grpc_query = bool(parse_qs(parsed.query).get("grpc"))
            protocol = "grpc" if (grpc_endpoint or has_grpc_query) else "http"

        if protocol == "grpc":
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
                OTLPSpanExporter as OTLPGrpcSpanExporter,
            )

            exporter: SpanExporter = OTLPGrpcSpanExporter(
                endpoint=grpc_endpoint or _dsn_to_otlp_grpc_endpoint(dsn),
                headers=(("uptrace-dsn", dsn),),
            )
        elif protocol == "http":
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter as OTLPHttpSpanExporter,
            )

            exporter = OTLPHttpSpanExporter(
                endpoint=traces_endpoint or _dsn_to_otlp_trace_endpoint(dsn),
                headers={"uptrace-dsn": dsn},
            )
        else:
            raise ValueError("UPTRACE_OTLP_PROTOCOL must be 'http' or 'grpc'.")

        provider = TracerProvider(
            resource=Resource.create(
                {
                    "service.name": service_name,
                    "service.version": service_version,
                    "deployment.environment": service_environment,
                }
            )
        )
        provider.add_span_processor(BatchSpanProcessor(exporter))
        trace.set_tracer_provider(provider)

        # The async engines already exist at this point; instrument their sync
        # adapters so database calls appear as spans in request traces.
        from open_workshop_manager.sql_logic import sql_account, sql_catalog, sql_statistics

        SQLAlchemyInstrumentor().instrument(engines=[
            sql_account.async_engine.sync_engine,
            sql_catalog.async_engine.sync_engine,
            sql_statistics.async_engine.sync_engine,
        ])

        fastapi_instrumentor = FastAPIInstrumentor()
        try:
            fastapi_instrumentor.instrument_app(
                app,
                excluded_urls=fastapi_excluded_urls,
                server_request_hook=_fastapi_server_request_hook,
                exclude_spans=fastapi_exclude_spans,
            )
        except TypeError:
            # Compatibility with versions without `exclude_spans`.
            fastapi_instrumentor.instrument_app(
                app,
                excluded_urls=fastapi_excluded_urls,
                server_request_hook=_fastapi_server_request_hook,
            )

        aiohttp_instrumentor = AioHttpClientInstrumentor()
        try:
            aiohttp_instrumentor.instrument(
                span_name=_aiohttp_span_name,
                request_hook=_aiohttp_request_hook,
                url_filter=_strip_url_query,
            )
        except TypeError:
            # Compatibility with older instrumentation versions.
            aiohttp_instrumentor.instrument(
                span_name=_aiohttp_span_name,
                url_filter=_strip_url_query,
            )
        atexit.register(_shutdown_provider, provider)

        _INSTRUMENTED = True
        setattr(app, "_uptrace_telemetry_enabled", True)
        _LOG.info("Uptrace telemetry enabled for service %s via %s.", service_name, protocol)
        return True
    except ImportError:
        _LOG.exception("OpenTelemetry packages are missing. Install dependencies from requirements.txt.")
        return False
    except Exception:
        _LOG.exception("Failed to initialize Uptrace telemetry.")
        return False


def _shutdown_provider(provider: _SupportsShutdown) -> None:
    try:
        provider.shutdown()
    except Exception:
        _LOG.exception("Failed to shutdown telemetry provider cleanly.")
