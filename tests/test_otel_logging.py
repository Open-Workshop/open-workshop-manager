import atexit
import logging
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.sdk.trace import TracerProvider

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from open_workshop_manager import otel_logging


class OtelLoggingTests(unittest.TestCase):
    def test_http_export_preserves_active_trace(self):
        bodies = []

        class Collector(BaseHTTPRequestHandler):
            def do_POST(self):
                bodies.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(200)
                self.end_headers()
            def log_message(self, *_args): pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        root = logging.getLogger()
        previous = set(root.handlers)
        logger = logging.getLogger("ow.test")
        previous_level = logger.level
        logger.setLevel(logging.WARNING)
        provider = otel_logging.setup(f"http://127.0.0.1:{server.server_port}/v1/logs", "test-service", "test", "test")
        traces = TracerProvider()
        try:
            with traces.get_tracer(__name__).start_as_current_span("request") as span:
                expected = span.get_span_context()
                logger.warning("correlated test log")
            self.assertTrue(provider.force_flush())
            self.assertTrue(bodies)
            payload = ExportLogsServiceRequest.FromString(bodies[0])
            record = payload.resource_logs[0].scope_logs[0].log_records[0]
            self.assertEqual(int.from_bytes(record.trace_id, "big"), expected.trace_id)
            self.assertEqual(int.from_bytes(record.span_id, "big"), expected.span_id)
            self.assertEqual(record.body.string_value, "correlated test log")
        finally:
            for handler in set(root.handlers) - previous:
                root.removeHandler(handler)
                handler.close()
            atexit.unregister(provider.shutdown)
            provider.shutdown()
            otel_logging._provider = None
            logger.setLevel(previous_level)
            traces.shutdown()
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
