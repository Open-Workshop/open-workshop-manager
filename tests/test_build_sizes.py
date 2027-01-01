import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, Response

from open_workshop_manager.app import api_catalog_statistics as stats
from open_workshop_manager.mods import build_sizes


class CatalogSizesTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_reads_share_only_the_authorized_snapshot(self):
        request = SimpleNamespace(app=FastAPI())

        async def collect(include_unpublished):
            await asyncio.sleep(0)
            return {"builds_count": 8 if include_unpublished else 3}

        with (
            patch.object(stats, "_collect", side_effect=collect) as lookup,
            patch.object(stats.tools, "access_admin", AsyncMock()) as admin,
            patch.object(stats, "monotonic", return_value=40) as now,
        ):
            results = await asyncio.gather(
                *(stats.get_catalog_statistics(request, Response()) for _ in range(8))
            )
            self.assertEqual(results, [{"builds_count": 3}] * 8)
            lookup.assert_awaited_once_with(False)
            response = Response()
            full = await stats.get_catalog_statistics(request, response, True)
            self.assertEqual(response.headers["cache-control"], "private, no-store")
            self.assertEqual(full["builds_count"], 8)
            admin.side_effect = stats.standarts.ForbiddenError()
            with self.assertRaises(stats.standarts.ForbiddenError):
                await stats.get_catalog_statistics(request, Response(), True)
            self.assertEqual(
                await stats.get_catalog_statistics(request, Response()), results[0]
            )
            self.assertEqual(lookup.await_count, 2)
            now.return_value += 16
            await stats.get_catalog_statistics(request, Response())
            self.assertEqual(lookup.await_count, 3)

    async def test_oversized_selection_never_sends_or_sums_a_partial_list(self):
        session = AsyncMock()
        rows = [(i, "jar", f"mods/{i}/file", 12, 14, 11) for i in range(1, 4)]
        session.execute.return_value = SimpleNamespace(all=lambda: rows)
        with (
            patch.object(build_sizes, "_MAX_REQUEST_BYTES", 25),
            patch.object(stats.tools, "storage_torrent_bytes", AsyncMock()) as storage,
        ):
            selection = await build_sizes.select_files(
                session, include_unpublished=True
            )
            sizes = await selection.sizes()
            storage.assert_not_awaited()
            self.assertEqual((sizes.size_direct, sizes.size_unpacked), (36, 42))
            self.assertIsNone(sizes.size_torrent)
