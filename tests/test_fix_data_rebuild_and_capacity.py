import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

try:
    import rapidfuzz  # noqa: F401
except ImportError:
    stub = types.ModuleType("rapidfuzz")
    stub.fuzz = SimpleNamespace(WRatio=lambda *_a, **_k: 0)
    stub.process = SimpleNamespace(extract=lambda *_a, **_k: [])
    sys.modules["rapidfuzz"] = stub

from pymongo.errors import BulkWriteError

from database.db import AllClustersFullError, Database
from database.shard_router import ShardRouter
from tools.rebuild_registry import rebuild_registry


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows

    def sort(self, *_a):
        self.rows = sorted(self.rows, key=lambda r: r["_id"])
        return self

    def limit(self, n):
        self.rows = self.rows[:n]
        return self

    async def to_list(self, length=None):
        return list(self.rows)


class FakeMovies:
    def __init__(self, rows):
        self.rows = rows

    def find(self, query, _projection=None):
        floor = (query.get("_id") or {}).get("$gt")
        return FakeCursor([r for r in self.rows if floor is None or r["_id"] > floor])


class FakeRegistry:
    def __init__(self, rows=()):
        self.rows = list(rows)

    async def delete_many(self, _query):
        self.rows = []

    async def insert_many(self, docs, ordered=False):
        errors = []
        for index, doc in enumerate(docs):
            if any(doc["file_id"] == r["file_id"] for r in self.rows):
                errors.append({"index": index, "code": 11000})
            else:
                self.rows.append(doc)
        if errors:
            raise BulkWriteError({"writeErrors": errors})


class RebuildRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_rebuild_replaces_stale_rows_and_counts_duplicates(self):
        stale = FakeRegistry([{"file_id": "lost", "cluster": 4}, {"file_id": "x"}])
        shard1 = FakeMovies([{"_id": 1, "file_id": "a", "file_unique_id": "ua"}, {"_id": 2}])
        shard2 = FakeMovies([{"_id": 1, "file_id": "b"}, {"_id": 2, "file_id": "a"}])

        dry = await rebuild_registry(stale, [shard1, shard2], batch_size=1)
        self.assertEqual(len(stale.rows), 2)  # dry run writes nothing
        self.assertEqual(dry["scanned"], 4)

        stats = await rebuild_registry(stale, [shard1, shard2], apply=True, batch_size=1)

        self.assertEqual(
            stats, {"scanned": 4, "inserted": 2, "duplicates": 1, "skipped_no_file_id": 1}
        )
        by_id = {row["file_id"]: row for row in stale.rows}
        self.assertEqual(set(by_id), {"a", "b"})
        self.assertEqual(by_id["a"]["cluster"], 1)
        self.assertEqual(by_id["a"]["movie_id"], "1")
        self.assertEqual(by_id["a"]["file_unique_id"], "ua")
        self.assertIs(by_id["a"]["location_pending"], False)
        self.assertEqual(by_id["b"]["cluster"], 2)


def bare_database(router, size):
    database = Database.__new__(Database)
    database.registry_col = SimpleNamespace(delete_many=AsyncMock())
    database.file_cols = [SimpleNamespace(insert_many=AsyncMock()) for _ in range(2)]
    database.dbs = [object(), object()]
    database.shard_router = router
    database.get_db_size = AsyncMock(return_value=size)
    database.hydrate_shard_health = AsyncMock()
    database.publish_shard_health = AsyncMock()
    database._registry_bulk_reserve = AsyncMock(side_effect=lambda files: ([f["file_id"] for f in files], 0))
    database._invalidate_file_count = Mock()
    return database


class UnsavedBatchTests(unittest.IsolatedAsyncioTestCase):
    FILES = [{"file_id": "f1", "file_name": "Movie.2020.mkv"}]

    async def test_all_shards_full_raises_all_clusters_full(self):
        router = ShardRouter(2)
        database = bare_database(router, 460)  # both shards measure over the limit
        with self.assertRaises(AllClustersFullError):
            await database.save_files_bulk(self.FILES)

    async def test_unavailable_shard_is_retryable_not_full(self):
        router = ShardRouter(2)
        router.record_size(0, 460)
        router.mark_unavailable(1, "timeout")
        database = bare_database(router, 460)
        with self.assertRaises(RuntimeError) as ctx:
            await database.save_files_bulk(self.FILES)
        self.assertNotIsInstance(ctx.exception, AllClustersFullError)


if __name__ == "__main__":
    unittest.main()
