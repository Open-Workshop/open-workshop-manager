from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from yarl import URL

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from open_workshop_manager import telemetry
from open_workshop_manager.uploads import api_uploads


class TelemetryPrivacyTests(unittest.TestCase):
    def test_server_span_never_contains_query_credentials(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        app = FastAPI()
        app.get("/callback")(lambda: {"ok": True})
        FastAPIInstrumentor.instrument_app(
            app, tracer_provider=provider,
            server_request_hook=telemetry._fastapi_server_request_hook,
            exclude_spans=["receive", "send"],
        )
        try:
            self.assertEqual(TestClient(app).get("/callback?token=example-secret&code=other-secret").status_code, 200)
            spans = exporter.get_finished_spans()
            self.assertTrue(spans)
            self.assertNotIn("example-secret", repr(spans[0].attributes))
            self.assertNotIn("other-secret", repr(spans[0].attributes))
            self.assertEqual(spans[0].attributes["http.target"], "/callback")
        finally:
            FastAPIInstrumentor.uninstrument_app(app)
            provider.shutdown()

    def test_outgoing_hook_and_url_filter_drop_query(self):
        class Span:
            attributes = {}
            def is_recording(self): return True
            def update_name(self, _name): pass
            def set_attribute(self, key, value): self.attributes[key] = value

        url = URL("https://example.test/transfer/upload?token=example-secret")
        span = Span()
        telemetry._aiohttp_request_hook(span, SimpleNamespace(method="POST", url=url))
        self.assertNotIn("example-secret", repr(span.attributes))
        self.assertEqual(telemetry._strip_url_query(url), "https://example.test/transfer/upload")

    def test_upload_job_uses_same_canonical_id_as_storage(self):
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer(__name__)
        with tracer.start_as_current_span("upload"):
            api_uploads._trace_upload("ca220d4464d04f7fa6749dc5cf6fe181")
        self.assertEqual(
            exporter.get_finished_spans()[0].attributes["ow.storage.job.id"],
            "ca220d44-64d0-4f7f-a674-9dc5cf6fe181",
        )
        provider.shutdown()

    def test_log_exporter_is_configured_even_without_traces(self):
        from open_workshop_manager import otel_logging
        app = FastAPI()
        with (
            patch.object(telemetry, "_INSTRUMENTED", False),
            patch.object(telemetry.settings, "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "http://127.0.0.1:4318/v1/logs"),
            patch.object(telemetry.settings, "UPTRACE_DSN", ""),
            patch.object(otel_logging, "setup") as setup,
        ):
            self.assertFalse(telemetry.setup_uptrace_telemetry(app))
            self.assertEqual(setup.call_args.args[0], "http://127.0.0.1:4318/v1/logs")


if __name__ == "__main__":
    unittest.main()
