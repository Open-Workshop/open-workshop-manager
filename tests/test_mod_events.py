from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from open_workshop_manager import mod_events


class _FakeJetStream:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def publish(self, subject, payload, timeout=None, stream=None, headers=None):
        self.calls.append(
            {
                "subject": subject,
                "payload": payload,
                "timeout": timeout,
                "stream": stream,
                "headers": headers,
            }
        )
        return SimpleNamespace(stream=stream, seq=42)


class ModEventsTests(unittest.TestCase):
    def tearDown(self) -> None:
        mod_events._jetstream = None

    def test_download_event_has_its_own_stream_subject(self) -> None:
        self.assertIn("mods.downloaded", mod_events._stream_subjects())
        payload = mod_events._build_payload(
            mod_events.MOD_EVENT_DOWNLOADED, 17, "Demo", None, 0
        )
        self.assertEqual(payload["event"], "mod.downloaded")

    def test_outbox_retry_interval_must_be_explicit(self) -> None:
        with patch.object(mod_events.config, "_LEGACY_CONFIG", None):
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(ValueError, "NATS_OUTBOX_RETRY_SECONDS"):
                    mod_events.config.nats_outbox_retry_seconds()
            for value in ("", "0", "-1", "invalid"):
                with (
                    self.subTest(value=value),
                    patch.dict(os.environ, {"NATS_OUTBOX_RETRY_SECONDS": value}),
                ):
                    with self.assertRaisesRegex(
                        ValueError, "NATS_OUTBOX_RETRY_SECONDS"
                    ):
                        mod_events.config.nats_outbox_retry_seconds()
            with patch.dict(os.environ, {"NATS_OUTBOX_RETRY_SECONDS": "3"}):
                self.assertEqual(mod_events.config.nats_outbox_retry_seconds(), 3)

    def test_publish_mod_event_sends_required_payload_fields(self) -> None:
        fake_jetstream = _FakeJetStream()
        mod_events._jetstream = fake_jetstream

        with (
            patch.object(
                mod_events.config,
                "NATS_MOD_EVENTS_ENABLED",
                True,
            ),
            patch.object(
                mod_events.config,
                "NATS_MOD_EVENTS_STREAM",
                "MOD_EVENTS",
            ),
            patch.object(
                mod_events.config,
                "NATS_MOD_EVENTS_SUBJECT_PREFIX",
                "mods",
            ),
            patch.object(
                mod_events.config,
                "NATS_PUBLISH_TIMEOUT_SECONDS",
                3,
            ),
        ):
            asyncio.run(
                mod_events._publish_encoded(
                    mod_events.MOD_EVENT_CHANGED,
                    17,
                    json.dumps(
                        mod_events._build_payload(
                            mod_events.MOD_EVENT_CHANGED, 17, "Demo Mod", "Full text", 0
                        )
                    ).encode(),
                )
            )

        self.assertEqual(len(fake_jetstream.calls), 1)
        call = fake_jetstream.calls[0]
        self.assertEqual(call["subject"], "mods.changed")
        self.assertEqual(call["stream"], "MOD_EVENTS")
        self.assertEqual(call["timeout"], 3.0)

        payload = json.loads(call["payload"].decode("utf-8"))
        self.assertEqual(payload["event"], "mod.changed")
        self.assertEqual(payload["id"], 17)
        self.assertEqual(payload["title"], "Demo Mod")
        self.assertEqual(payload["full_description"], "Full text")
        self.assertEqual(payload["public"], 0)
        self.assertIn("occurred_at", payload)

    def test_publish_mod_rating_event_sends_vote_details(self) -> None:
        fake_jetstream = _FakeJetStream()
        mod_events._jetstream = fake_jetstream

        with (
            patch.object(
                mod_events.config,
                "NATS_MOD_EVENTS_ENABLED",
                True,
            ),
            patch.object(
                mod_events.config,
                "NATS_MOD_EVENTS_STREAM",
                "MOD_EVENTS",
            ),
            patch.object(
                mod_events.config,
                "NATS_MOD_EVENTS_SUBJECT_PREFIX",
                "mods",
            ),
            patch.object(
                mod_events.config,
                "NATS_PUBLISH_TIMEOUT_SECONDS",
                3,
            ),
        ):
            asyncio.run(
                mod_events._publish_encoded(
                    mod_events.MOD_EVENT_RATED,
                    17,
                    json.dumps(
                        mod_events._build_payload(
                            mod_events.MOD_EVENT_RATED,
                            17,
                            "Demo Mod",
                            "Full text",
                            0,
                            extra={
                                "voter_id": 99,
                                "vote_value": -1,
                                "rating": 40,
                                "votes_count": 12,
                            },
                        )
                    ).encode(),
                )
            )

        self.assertEqual(len(fake_jetstream.calls), 1)
        call = fake_jetstream.calls[0]
        self.assertEqual(call["subject"], "mods.rated")
        payload = json.loads(call["payload"].decode("utf-8"))
        self.assertEqual(payload["event"], "mod.rated")
        self.assertEqual(payload["voter_id"], 99)
        self.assertEqual(payload["vote_value"], -1)
        self.assertEqual(payload["rating"], 40)
        self.assertEqual(payload["votes_count"], 12)

    def test_publish_propagates_the_producer_trace_in_nats_headers(self) -> None:
        fake_jetstream = _FakeJetStream()
        mod_events._jetstream = fake_jetstream
        provider = TracerProvider()
        tracer = provider.get_tracer(__name__)

        with (
            patch.object(mod_events.config, "NATS_MOD_EVENTS_ENABLED", True),
            patch.object(trace, "get_tracer", return_value=tracer),
            tracer.start_as_current_span("request") as request_span,
        ):
            asyncio.run(
                mod_events._publish_encoded(mod_events.MOD_EVENT_CHANGED, 17, b"{}")
            )

        headers = fake_jetstream.calls[0]["headers"]
        extracted = TraceContextTextMapPropagator().extract(headers)
        context = trace.get_current_span(extracted).get_span_context()
        self.assertEqual(context.trace_id, request_span.get_span_context().trace_id)
        self.assertNotEqual(context.span_id, request_span.get_span_context().span_id)
        provider.shutdown()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
