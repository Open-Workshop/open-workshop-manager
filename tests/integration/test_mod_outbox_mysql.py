"""Durable mod events using an explicitly disposable local MySQL database."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from sqlalchemy import inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from open_workshop_manager import mod_events
from open_workshop_manager.sql_logic import sql_catalog as catalog
from scripts.ensure_mod_event_outbox import check_and_install

MYSQL_URL = os.environ.get("OW_OUTBOX_TEST_MYSQL_URL")


@unittest.skipUnless(MYSQL_URL, "requires an empty local ow_test_ MySQL database")
class ModOutboxMySQLTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = make_url(MYSQL_URL)
        if (
            url.drivername != "mysql+aiomysql"
            or url.host not in {"localhost", "127.0.0.1", "::1"}
            or not (url.database or "").startswith("ow_test_")
        ):
            self.fail("test requires a local, explicitly named ow_test_ database")
        self.engine = create_async_engine(url, isolation_level="REPEATABLE READ")
        async with self.engine.begin() as conn:
            if await conn.run_sync(lambda sync: inspect(sync).get_table_names()):
                self.fail("test database must be empty")
            await conn.run_sync(catalog.ModEventOutbox.__table__.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(catalog.ModEventOutbox.__table__.drop)
        await self.engine.dispose()

    async def queue(self):
        with patch.object(mod_events, "_enabled", return_value=True):
            async with self.sessions.begin() as session:
                await mod_events.enqueue_mod_event(
                    session, "changed", 7, "Mod", None, 0
                )

    async def rows(self):
        async with self.sessions() as session:
            return (
                (await session.execute(select(catalog.ModEventOutbox))).scalars().all()
            )

    async def test_event_rolls_back_with_its_transaction(self):
        with patch.object(mod_events, "_enabled", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                async with self.sessions.begin() as session:
                    await mod_events.enqueue_mod_event(
                        session, "changed", 7, "Mod", None, 0
                    )
                    raise RuntimeError("rollback")
        self.assertEqual(await self.rows(), [])

    async def test_outbox_migration_is_explicit_and_idempotent(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(catalog.ModEventOutbox.__table__.drop)
        self.assertEqual(await check_and_install(self.engine, apply=False), 0)
        async with self.engine.connect() as conn:
            self.assertFalse(
                await conn.run_sync(
                    lambda sync: inspect(sync).has_table("mod_event_outbox")
                )
            )
        self.assertEqual(await check_and_install(self.engine, apply=True), 0)
        self.assertEqual(await check_and_install(self.engine, apply=True), 0)
        await self.queue()
        self.assertEqual(len(await self.rows()), 1)

    async def test_deferred_publish_keeps_the_originating_trace(self):
        provider, exporter = TracerProvider(), InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer(__name__)
        headers = []

        class Broker:
            async def publish(self, subject, payload, **kwargs):
                headers.append(kwargs["headers"])
                return SimpleNamespace(stream="MOD_EVENTS", seq=1)

        try:
            with tracer.start_as_current_span("request") as root:
                await self.queue()
            with (
                patch.object(catalog, "AsyncSessionLocal", self.sessions),
                patch.object(mod_events, "_jetstream", Broker()),
                patch.object(trace, "get_tracer", return_value=tracer),
            ):
                self.assertTrue(await mod_events._drain_one())
            extracted = TraceContextTextMapPropagator().extract(headers[0])
            published = trace.get_current_span(extracted).get_span_context()
            self.assertEqual(published.trace_id, root.get_span_context().trace_id)
            spans = {span.name: span for span in exporter.get_finished_spans()}
            self.assertEqual(
                spans["NATS publish"].parent.span_id, root.get_span_context().span_id
            )
        finally:
            provider.shutdown()

    async def test_failed_or_uncertain_publish_is_retried_with_same_event_id(self):
        await self.queue()
        calls = []

        class Broker:
            async def publish(self, subject, payload, **kwargs):
                calls.append(
                    (subject, json.loads(payload), kwargs["headers"]["Nats-Msg-Id"])
                )
                if len(calls) == 1:
                    raise TimeoutError("reply was lost")
                return SimpleNamespace(stream="MOD_EVENTS", seq=1)

        with (
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(mod_events, "_jetstream", Broker()),
        ):
            with self.assertRaises(TimeoutError):
                await mod_events._drain_one()
            self.assertEqual(len(await self.rows()), 1)
            self.assertTrue(await mod_events._drain_one())
        self.assertEqual(await self.rows(), [])
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[0][1]["id"], 7)

    async def test_two_workers_do_not_publish_the_same_row_concurrently(self):
        await self.queue()
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        class Broker:
            async def publish(self, subject, payload, **kwargs):
                calls.append(kwargs["headers"]["Nats-Msg-Id"])
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
                return SimpleNamespace(stream="MOD_EVENTS", seq=1)

        with (
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(mod_events, "_jetstream", Broker()),
        ):
            first = asyncio.create_task(mod_events._drain_one())
            await asyncio.wait_for(entered.wait(), 5)
            second = asyncio.create_task(mod_events._drain_one())
            await asyncio.sleep(0.1)
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), 5)
        self.assertEqual(len(calls), 1)
        self.assertEqual(await self.rows(), [])

    async def test_real_jetstream_deduplicates_an_uncertain_ack(self):
        url = os.environ.get("OW_OUTBOX_TEST_NATS_URL")
        if not url:
            self.skipTest("requires a disposable local JetStream server")
        parsed = urlsplit(url)
        if parsed.scheme != "nats" or parsed.hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            self.fail("test requires a local NATS server")
        import nats

        client = await nats.connect(servers=[url])
        js = client.jetstream()
        suffix = uuid.uuid4().hex
        stream = "OW_TEST_" + suffix
        prefix = "owtest." + suffix
        await js.add_stream(name=stream, subjects=[prefix + ".*"])
        calls = 0

        class LostAck:
            async def publish(self, *args, **kwargs):
                nonlocal calls
                calls += 1
                result = await js.publish(*args, **kwargs)
                if calls == 1:
                    raise TimeoutError("simulated lost acknowledgement")
                return result

        try:
            await self.queue()
            with (
                patch.object(catalog, "AsyncSessionLocal", self.sessions),
                patch.object(mod_events, "_jetstream", LostAck()),
                patch.object(mod_events.config, "NATS_MOD_EVENTS_STREAM", stream),
                patch.object(
                    mod_events.config, "NATS_MOD_EVENTS_SUBJECT_PREFIX", prefix
                ),
            ):
                with self.assertRaises(TimeoutError):
                    await mod_events._drain_one()
                self.assertEqual(len(await self.rows()), 1)
                self.assertTrue(await mod_events._drain_one())
            self.assertEqual(await self.rows(), [])
            self.assertEqual((await js.stream_info(stream)).state.messages, 1)
            self.assertEqual(
                json.loads((await js.get_msg(stream, seq=1)).data)["id"], 7
            )
        finally:
            await js.delete_stream(stream)
            await client.close()

    async def test_worker_reconnects_and_delivers_existing_backlog(self):
        url = os.environ.get("OW_OUTBOX_TEST_NATS_URL")
        if not url:
            self.skipTest("requires a disposable local JetStream server")
        parsed = urlsplit(url)
        if parsed.scheme != "nats" or parsed.hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            self.fail("test requires a local NATS server")
        import nats

        monitor = await nats.connect(servers=[url])
        js = monitor.jetstream()
        suffix = uuid.uuid4().hex
        stream, prefix = "OW_TEST_" + suffix, "owtest." + suffix
        await self.queue()
        original_connect = mod_events._connect
        attempts = 0

        async def flaky_connect():
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                raise OSError("simulated broker outage")
            await original_connect()

        try:
            with (
                patch.object(catalog, "AsyncSessionLocal", self.sessions),
                patch.object(mod_events.config, "NATS_URLS", [url]),
                patch.object(mod_events.config, "NATS_MOD_EVENTS_ENABLED", True),
                patch.object(mod_events.config, "NATS_MOD_EVENTS_STREAM", stream),
                patch.object(
                    mod_events.config, "NATS_MOD_EVENTS_SUBJECT_PREFIX", prefix
                ),
                patch.object(
                    mod_events.config, "nats_outbox_retry_seconds", return_value=1
                ),
                patch.object(mod_events, "_connect", side_effect=flaky_connect),
            ):
                await mod_events.start()

                async def wait_for_delivery():
                    while await self.rows():
                        await asyncio.sleep(0.1)

                await asyncio.wait_for(wait_for_delivery(), 8)
                await mod_events.stop()
            self.assertGreaterEqual(attempts, 3)
            self.assertEqual((await js.stream_info(stream)).state.messages, 1)
        finally:
            await mod_events.stop()
            try:
                await js.delete_stream(stream)
            finally:
                await monitor.close()

    async def test_start_does_not_wait_for_an_offline_broker(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        with (
            patch.object(mod_events.config, "NATS_URLS", [f"nats://127.0.0.1:{port}"]),
            patch.object(mod_events.config, "NATS_MOD_EVENTS_ENABLED", True),
            patch.object(
                mod_events.config, "nats_outbox_retry_seconds", return_value=1
            ),
        ):
            try:
                await asyncio.wait_for(mod_events.start(), timeout=1)
            finally:
                await mod_events.stop()

    async def test_worker_replaces_a_closed_nats_connection(self):
        url = os.environ.get("OW_OUTBOX_TEST_NATS_URL")
        if not url:
            self.skipTest("requires a disposable local JetStream server")
        parsed = urlsplit(url)
        if parsed.scheme != "nats" or parsed.hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            self.fail("test requires a local NATS server")
        import nats

        closed = await nats.connect(servers=[url])
        stale_js = closed.jetstream()
        await closed.close()
        monitor = await nats.connect(servers=[url])
        js = monitor.jetstream()
        suffix = uuid.uuid4().hex
        stream, prefix = "OW_TEST_" + suffix, "owtest." + suffix
        await self.queue()
        try:
            with (
                patch.object(catalog, "AsyncSessionLocal", self.sessions),
                patch.object(mod_events.config, "NATS_URLS", [url]),
                patch.object(mod_events.config, "NATS_MOD_EVENTS_ENABLED", True),
                patch.object(mod_events.config, "NATS_MOD_EVENTS_STREAM", stream),
                patch.object(
                    mod_events.config, "NATS_MOD_EVENTS_SUBJECT_PREFIX", prefix
                ),
                patch.object(
                    mod_events.config, "nats_outbox_retry_seconds", return_value=1
                ),
                patch.object(mod_events, "_nats_client", closed),
                patch.object(mod_events, "_jetstream", stale_js),
            ):
                await mod_events.start()

                async def wait_for_delivery():
                    while await self.rows():
                        await asyncio.sleep(0.1)

                await asyncio.wait_for(wait_for_delivery(), 8)
                await mod_events.stop()
            self.assertEqual((await js.stream_info(stream)).state.messages, 1)
        finally:
            await mod_events.stop()
            try:
                await js.delete_stream(stream)
            finally:
                await monitor.close()
