import asyncio
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

from open_workshop_manager import tools


SECRET = "local-test-secret-for-storage-management"


class Response:
    def __init__(self, status, payload=None, headers=None):
        self.status = status
        self.payload = payload
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def json(self):
        return self.payload


class DedupDeleteTests(unittest.TestCase):
    def invoke(self, replies, kind="resource", path="mods/42/7.webp"):
        calls = []

        class Session:
            def post(self, url, **kwargs):
                calls.append((url, dict(kwargs["data"]), kwargs["headers"]["Authorization"]))
                reply = replies.pop(0)
                if reply.status == 202 and reply.payload is None:
                    reply.payload = {"request_id": kwargs["data"]["request_id"], "status": "queued"}
                return reply

        @asynccontextmanager
        async def scope(**_kwargs):
            yield Session()

        with patch.object(tools.config, "storage_manage_token", "test-secret"), \
             patch.object(tools.config, "TRANSFER_JWT_SECRET", SECRET), \
             patch.object(tools.config, "STORAGE_URL", "https://public.example"), \
             patch.object(tools.config, "STORAGE_INTERNAL_URL", "http://private.example"), \
             patch.object(tools.config, "STORAGE_DELETE_TIMEOUT_SECONDS", 10), \
             patch.object(tools.outbound_http, "session_scope", scope), \
             patch.object(tools.asyncio, "sleep", AsyncMock()):
            result = asyncio.run(tools.storage_file_delete(kind, path))
        return result, calls

    def test_waits_with_same_request_id_until_confirmed(self):
        result, calls = self.invoke([
            Response(202, headers={"Retry-After": "1"}),
            Response(200, {"operation": "delete_file", "object_key": "resource/mods/42/7.webp"}),
        ])
        self.assertTrue(result)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "http://private.example/transfer/delete")
        self.assertEqual(calls[0][1]["request_id"], calls[1][1]["request_id"])
        self.assertEqual(calls[0][2], calls[1][2])
        with patch.object(tools.config, "TRANSFER_JWT_SECRET", SECRET):
            claims = tools.decode_transfer_jwt(
                calls[0][2].removeprefix("Bearer "),
                audience="storage-management",
                issuer="manager",
            )
        self.assertIsNotNone(claims)
        self.assertEqual(claims["operation"], "delete")
        self.assertEqual(claims["request_id"], calls[0][1]["request_id"])
        self.assertEqual(claims["type"], "resource")
        self.assertEqual(claims["path"], "mods/42/7.webp")

    def test_conflict_and_wrong_result_do_not_report_success(self):
        result, _ = self.invoke([Response(409)])
        self.assertFalse(result)
        result, _ = self.invoke([Response(200, {"operation": "delete_file", "object_key": "resource/other"})])
        self.assertFalse(result)
        result, _ = self.invoke([Response(202, headers={"Retry-After": "0"})])
        self.assertFalse(result)
        result, _ = self.invoke([Response(202, payload={"request_id": "other", "status": "queued"}, headers={"Retry-After": "1"})])
        self.assertFalse(result)

    def test_archive_delete_uses_the_archive_operation(self):
        result, calls = self.invoke([
            Response(200, {"operation": "delete", "object_key": "archive/mods/42/main.zip"})
        ], kind="archive", path="mods/42/main.zip")
        self.assertTrue(result)
        self.assertEqual(calls[0][1]["type"], "archive")

    def test_move_uses_internal_address(self):
        calls = []

        class MoveResponse(Response):
            async def text(self):
                return '{"direct_bytes": 1, "torrent_bytes": 1, "unpacked_bytes": 1}'

        class Session:
            def post(self, url, **_kwargs):
                calls.append(url)
                return MoveResponse(200)

        @asynccontextmanager
        async def scope(**_kwargs):
            yield Session()

        with patch.object(tools.config, "TRANSFER_JWT_SECRET", SECRET), \
             patch.object(tools.config, "STORAGE_URL", "https://public.example"), \
             patch.object(tools.config, "STORAGE_INTERNAL_URL", "http://private.example"), \
             patch.object(tools.config, "STORAGE_TIMEOUT_SECONDS", 10), \
             patch.object(tools.outbound_http, "session_scope", scope):
            result = asyncio.run(tools.storage_job_move("job", "archive", "mods/42/main.zip"))
        self.assertTrue(result[2])
        self.assertEqual(calls, ["http://private.example/transfer/move"])
