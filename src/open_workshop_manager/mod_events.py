"""NATS JetStream publisher for mod lifecycle and rating events."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select

from open_workshop_manager import settings as config
from open_workshop_manager.sql_logic import sql_catalog as catalog

logger = logging.getLogger(__name__)

MOD_EVENT_ADDED = "added"
MOD_EVENT_CHANGED = "changed"
MOD_EVENT_DELETED = "deleted"
MOD_EVENT_RATED = "rated"
MOD_EVENT_DOWNLOADED = "downloaded"
MOD_EVENT_TYPES = {
    MOD_EVENT_ADDED,
    MOD_EVENT_CHANGED,
    MOD_EVENT_DELETED,
    MOD_EVENT_RATED,
    MOD_EVENT_DOWNLOADED,
}

_nats_client: Any | None = None
_jetstream: Any | None = None
_outbox_task: asyncio.Task | None = None
_outbox_wakeup: asyncio.Event | None = None


def _subject_prefix() -> str:
    prefix = str(getattr(config, "NATS_MOD_EVENTS_SUBJECT_PREFIX", "mods") or "mods")
    return prefix.strip(". ") or "mods"


def _subject_for(event_type: str) -> str:
    return f"{_subject_prefix()}.{event_type}"


def _stream_subjects() -> list[str]:
    return [_subject_for(event_type) for event_type in sorted(MOD_EVENT_TYPES)]


def _nats_servers() -> list[str]:
    servers: list[str] = []
    configured_urls = getattr(config, "NATS_URLS", []) or []
    for item in configured_urls:
        server = str(item or "").strip()
        if server:
            servers.append(server)

    return list(dict.fromkeys(servers))


def _enabled() -> bool:
    return bool(getattr(config, "NATS_MOD_EVENTS_ENABLED", False))


def _build_payload(
    event_type: str,
    mod_id: int,
    title: str | None,
    full_description: str | None,
    public: int,
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    if event_type not in MOD_EVENT_TYPES:
        raise ValueError(f"Unsupported mod event type: {event_type}")

    payload = {
        "event": f"mod.{event_type}",
        "id": int(mod_id),
        "title": title or "",
        "full_description": full_description or "",
        "public": int(public),
        "occurred_at": datetime.now(timezone.utc).isoformat(),
    }
    for key, value in (extra or {}).items():
        if value is not None:
            payload[key] = value
    return payload


async def _connect() -> None:
    """Connect to NATS and ensure the JetStream stream exists when enabled."""
    global _jetstream, _nats_client

    if not _enabled() or _jetstream is not None:
        return

    servers = _nats_servers()
    if not servers:
        raise RuntimeError("NATS mod events enabled but no NATS_URLS configured")

    try:
        import nats
        from nats.js.api import StreamConfig
        from nats.js.errors import NotFoundError
    except ModuleNotFoundError as error:
        raise RuntimeError(
            "nats-py is not installed; NATS mod events are unavailable"
        ) from error

    try:
        timeout = float(getattr(config, "NATS_CONNECT_TIMEOUT_SECONDS", 2))
        _nats_client = await asyncio.wait_for(
            nats.connect(
                servers=servers,
                connect_timeout=timeout,
                name="open-workshop-manager",
            ),
            timeout=timeout * len(servers),
        )
        _jetstream = _nats_client.jetstream()

        stream_name = str(getattr(config, "NATS_MOD_EVENTS_STREAM", "MOD_EVENTS"))
        desired_subjects = _stream_subjects()
        try:
            info = await _jetstream.stream_info(stream_name)
        except NotFoundError:
            await _jetstream.add_stream(name=stream_name, subjects=desired_subjects)
        else:
            existing_subjects = list(
                getattr(getattr(info, "config", None), "subjects", None) or []
            )
            if set(existing_subjects) != set(desired_subjects):
                stream_config = getattr(info, "config", None)
                if stream_config is None:
                    stream_config = StreamConfig(
                        name=stream_name, subjects=desired_subjects
                    )
                else:
                    stream_config.subjects = desired_subjects
                await _jetstream.update_stream(stream_config)

        logger.info(
            "NATS mod events ready stream=%s subjects=%s",
            stream_name,
            desired_subjects,
        )
    except Exception:
        _jetstream = None
        if _nats_client is not None:
            try:
                await _nats_client.close()
            except Exception:
                logger.exception("Failed to close NATS client after startup error")
            _nats_client = None
        raise


async def start() -> None:
    """Start the durable publisher even if the broker is temporarily down."""
    global _outbox_task, _outbox_wakeup
    if not _enabled():
        logger.info("NATS mod events disabled")
        return
    if not _nats_servers():
        raise ValueError("NATS_URLS must be configured when mod events are enabled")
    retry_seconds = config.nats_outbox_retry_seconds()
    if _outbox_task is None or _outbox_task.done():
        _outbox_wakeup = asyncio.Event()
        _outbox_task = asyncio.create_task(_run_outbox(retry_seconds))


async def stop() -> None:
    """Close the NATS connection if it was opened."""
    global _jetstream, _nats_client, _outbox_task, _outbox_wakeup

    task = _outbox_task
    _outbox_task = None
    _outbox_wakeup = None
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    client = _nats_client
    _jetstream = None
    _nats_client = None
    if client is None:
        return

    try:
        await client.drain()
    except Exception:
        logger.exception("Failed to drain NATS client")
        try:
            await client.close()
        except Exception:
            logger.exception("Failed to close NATS client")


async def enqueue_mod_event(
    session,
    event_type: str,
    mod_id: int,
    title: str | None,
    full_description: str | None,
    public: int,
    *,
    extra: dict[str, object] | None = None,
) -> None:
    """Record the event in the same transaction as the corresponding change."""
    if not _enabled():
        return
    from opentelemetry import propagate

    payload = _build_payload(event_type, mod_id, title, full_description, public, extra)
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    trace_context = {
        key: carrier[key] for key in ("traceparent", "tracestate") if key in carrier
    }
    session.add(
        catalog.ModEventOutbox(
            event_id=uuid.uuid4().hex,
            event_type=event_type,
            mod_id=mod_id,
            payload=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            trace_context=json.dumps(trace_context, separators=(",", ":")),
        )
    )
    if _outbox_wakeup is not None:
        _outbox_wakeup.set()


async def _publish_encoded(
    event_type: str,
    mod_id: int,
    encoded_payload: bytes,
    *,
    event_id: str | None = None,
    parent_context: dict[str, str] | None = None,
) -> None:
    if _jetstream is None:
        raise RuntimeError("NATS mod event publisher is not connected")
    from opentelemetry import propagate, trace

    subject = _subject_for(event_type)
    stream_name = str(getattr(config, "NATS_MOD_EVENTS_STREAM", "MOD_EVENTS"))
    tracer = trace.get_tracer(__name__)
    server = urlsplit(_nats_servers()[0]) if _nats_servers() else None
    context = propagate.extract(parent_context) if parent_context else None
    with tracer.start_as_current_span(
        "NATS publish",
        context=context,
        kind=trace.SpanKind.PRODUCER,
        attributes={
            "messaging.system": "nats",
            "messaging.operation.name": "publish",
            "messaging.destination.name": subject,
            "server.address": (server.hostname if server else None) or "nats",
            "server.port": (server.port if server else None) or 4222,
        },
    ):
        headers: dict[str, str] = {}
        propagate.inject(headers)
        if event_id:
            headers["Nats-Msg-Id"] = event_id
        ack = await _jetstream.publish(
            subject,
            encoded_payload,
            timeout=float(getattr(config, "NATS_PUBLISH_TIMEOUT_SECONDS", 2)),
            stream=stream_name,
            headers=headers or None,
        )
    logger.debug(
        "NATS mod event published event=%s mod_id=%s stream=%s seq=%s",
        event_type,
        mod_id,
        getattr(ack, "stream", stream_name),
        getattr(ack, "seq", None),
    )


async def _drain_one() -> bool:
    """Serialize delivery across Manager processes; leave failed rows intact."""
    async with catalog.AsyncSessionLocal.begin() as session:
        event_id = await session.scalar(
            select(catalog.ModEventOutbox.id)
            .order_by(catalog.ModEventOutbox.id)
            .limit(1)
        )
        if event_id is None:
            return False
        row = await session.get(catalog.ModEventOutbox, event_id, with_for_update=True)
        if row is None:
            return True
        await _publish_encoded(
            row.event_type,
            row.mod_id,
            row.payload.encode("utf-8"),
            event_id=row.event_id,
            parent_context=json.loads(row.trace_context),
        )
        await session.delete(row)
    return True


async def _run_outbox(retry_seconds: int) -> None:
    global _jetstream, _nats_client
    last_error_type = None
    while True:
        try:
            if _nats_client is not None and _nats_client.is_closed:
                _jetstream = None
                _nats_client = None
            if _jetstream is None:
                await _connect()
            if _jetstream is None:
                raise RuntimeError("NATS mod event publisher is not connected")
            had_event = await _drain_one()
            if last_error_type is not None:
                logger.info("NATS outbox delivery recovered")
                last_error_type = None
            if had_event:
                continue
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if type(error) is not last_error_type:
                logger.exception("NATS outbox delivery failed; it will be retried")
                last_error_type = type(error)
        wakeup = _outbox_wakeup
        if wakeup is None:
            return
        try:
            await asyncio.wait_for(wakeup.wait(), timeout=retry_seconds)
        except asyncio.TimeoutError:
            pass
        finally:
            wakeup.clear()
