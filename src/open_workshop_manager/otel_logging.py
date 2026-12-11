"""Optional OTLP log delivery with the current trace and span identifiers."""
from __future__ import annotations

import atexit
import logging

_provider = None


class _NoExporterRecursion(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not record.name.startswith(("opentelemetry", "urllib3", "requests", "httpcore", "httpx"))


def setup(endpoint: str | None, service: str, version: str, environment: str):
    global _provider
    if not endpoint or _provider is not None:
        return _provider
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.instrumentation.logging.handler import LoggingHandler
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.resources import Resource

    provider = LoggerProvider(resource=Resource.create({
        "service.name": service, "service.version": version,
        "deployment.environment": environment,
    }))
    provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(endpoint=endpoint)))
    handler = LoggingHandler(level=logging.NOTSET, logger_provider=provider)
    handler.addFilter(_NoExporterRecursion())
    logging.getLogger().addHandler(handler)
    _provider = provider
    atexit.register(provider.shutdown)
    return provider
