import sys
import unittest
from pathlib import Path

import aiohttp
from aiohttp import web
from opentelemetry.instrumentation.aiohttp_client import AioHttpClientInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from open_workshop_manager import telemetry


class AiohttpTelemetryPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_request_does_not_export_url_credentials(self):
        async def handler(_request):
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/resource", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        instrumentor = AioHttpClientInstrumentor()
        instrumentor.instrument(tracer_provider=provider, url_filter=telemetry._strip_url_query,
                                request_hook=telemetry._aiohttp_request_hook)
        try:
            url = f"http://user:password@127.0.0.1:{port}/resource?token=query-secret#fragment-secret"
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    self.assertEqual(await response.text(), "ok")
            spans = exporter.get_finished_spans()
            self.assertEqual(len(spans), 1)
            attributes = repr(dict(spans[0].attributes))
            for secret in ("password", "query-secret", "fragment-secret"):
                self.assertNotIn(secret, attributes)
            self.assertEqual(spans[0].name, "GET /resource")
        finally:
            instrumentor.uninstrument()
            provider.shutdown()
            await runner.cleanup()


if __name__ == "__main__":
    unittest.main()
