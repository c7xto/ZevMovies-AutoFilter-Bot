"""Shard health, sizes, counts, caches and bot stats."""

import time
import asyncio
import logging
from pymongo.errors import AutoReconnect, ConnectionFailure
from database.shard_router import is_capacity_error
from database.local_state import local_state
from database.mongo_config import SHARD_OPERATION_TIMEOUT_SECONDS

logger = logging.getLogger("database.db")


class ShardsMixin:
    _DB_SIZE_TTL = 30  # seconds

    async def get_db_size(self, db_instance):
        """Return cached Atlas usage for the whole physical cluster.

        An Atlas M0 quota applies across every database on that cluster, not
        only this bot's ``<prefix>_Cluster_N`` database. Using ``dbstats`` for
        one database made a 514MB cluster look like 249MB and repeatedly sent
        writes to a server that Atlas had already made read-only.
        """
        now = time.time()
        key = id(db_instance)
        hit = self._db_size_cache.get(key)
        if hit and (now - hit[0]) < self._DB_SIZE_TTL:
            return hit[1]
        try:
            total_bytes = 0
            async for info in await db_instance.client.list_databases():
                if info.get("name") not in {"admin", "local", "config"}:
                    total_bytes += info.get("sizeOnDisk", 0)
            size = total_bytes / (1024 * 1024)
        except Exception as cluster_error:
            try:
                stats = await db_instance.command("dbstats")
                size = (
                    max(stats.get("storageSize", 0), stats.get("dataSize", 0)) + stats.get("indexSize", 0)
                ) / (1024 * 1024)
            except Exception as db_error:
                # Unknown usage must fail closed: skipping a temporarily
                # unavailable shard is safer than reserving IDs for writes
                # that cannot possibly be acknowledged.
                logger.warning(
                    "Could not determine cluster capacity (%s; fallback: %s)",
                    cluster_error,
                    db_error,
                )
                size = float("inf")
        self._db_size_cache[key] = (now, size)
        try:
            self.shard_router.record_size(self.dbs.index(db_instance), size)
        except (AttributeError, ValueError):
            pass
        return size

    def shard_health_snapshot(self):
        router = getattr(self, "shard_router", None)
        return router.snapshot() if router is not None else []

    def readable_shard_indices(self) -> list[int]:
        """Return shards that can serve reads without known outage delays."""
        router = getattr(self, "shard_router", None)
        if router is None:
            return list(range(len(self.file_cols)))
        return router.read_candidates()

    def unavailable_shards(self) -> list[int]:
        router = getattr(self, "shard_router", None)
        return router.unavailable() if router is not None else []

    def mark_shard_reachable(self, index: int, reason: str = "connection_ok"):
        router = getattr(self, "shard_router", None)
        if router is not None:
            router.mark_reachable(index, reason)

    def mark_shard_error(self, index: int, error: BaseException):
        """Remove a shard from reads only for connectivity/capacity failures.

        A Mongo ``maxTimeMS`` query timeout or an invalid admin pattern is an
        operation failure, not proof that the whole cluster is offline.
        """
        router = getattr(self, "shard_router", None)
        if router is not None and (
            is_capacity_error(error)
            or isinstance(error, (AutoReconnect, ConnectionFailure, OSError))
            or type(error).__name__
            in {"NetworkTimeout", "ServerSelectionTimeoutError", "TLSHandshakeError"}
        ):
            router.mark_error(index, error)

    async def probe_shards(self, *, force: bool = False):
        """Refresh read/write routing concurrently with bounded probes."""
        router = getattr(self, "shard_router", None)
        if router is None:
            return []

        async def _probe(index: int):
            db_instance = self.dbs[index]
            try:
                async with asyncio.timeout(SHARD_OPERATION_TIMEOUT_SECONDS):
                    await db_instance.command("ping")
                router.mark_reachable(index, "health_probe_ok")
                self._db_size_cache.pop(id(db_instance), None)
                async with asyncio.timeout(SHARD_OPERATION_TIMEOUT_SECONDS):
                    size = await self.get_db_size(db_instance)
                router.record_size(index, size)
            except Exception as exc:
                router.mark_error(index, exc)

        candidates = (
            [
                index
                for index, health in enumerate(router.snapshot())
                if health.get("state") != "quarantined"
            ]
            if force
            else router.probe_candidates()
        )
        if candidates:
            await asyncio.gather(*[_probe(index) for index in candidates])
        return self.shard_health_snapshot()

    async def get_total_files(self):
        cached_at, cached_count = self._file_count_cache
        if time.time() - cached_at < 30:
            return cached_count

        async def _count(index: int):
            col = self.file_cols[index]
            try:
                async with asyncio.timeout(SHARD_OPERATION_TIMEOUT_SECONDS):
                    count = await col.estimated_document_count()
                self._cluster_file_count_cache[index] = count
                self.mark_shard_reachable(index, "count_ok")
                return count
            except TimeoutError:
                logger.warning(
                    "File count timed out on Cluster %s; using last-known value",
                    index + 1,
                )
                return int(self._cluster_file_count_cache.get(index, 0))
            except Exception as exc:
                self.mark_shard_error(index, exc)
                logger.warning(
                    "File count using last-known value for Cluster %s error_type=%s",
                    index + 1,
                    type(exc).__name__,
                )
                return int(self._cluster_file_count_cache.get(index, 0))

        readable = self.readable_shard_indices()
        counts_by_index = {
            index: count
            for index, count in zip(readable, await asyncio.gather(*[_count(index) for index in readable]))
        }
        counts = [
            counts_by_index.get(index, int(self._cluster_file_count_cache.get(index, 0)))
            for index in range(len(self.file_cols))
        ]
        total = sum(counts)
        self._file_count_cache = (time.time(), total)
        return total

    def _invalidate_file_count(self):
        self._file_count_cache = (0.0, 0)

    async def run_upkeep(self):
        """Every process that reads the library needs this: bring a shard back
        soon after an outage, and drop expired cache entries."""
        ticks = 0
        while True:
            await asyncio.sleep(30)
            ticks += 1
            try:
                if self.unavailable_shards():
                    await self.probe_shards()
                if ticks % 10 == 0:
                    self.purge_caches()
            except Exception as error:
                logger.warning("Upkeep skipped: %s", type(error).__name__)

    def purge_caches(self):
        """Evict expired in-memory entries that were never read again."""
        return local_state.sweep()

    def cache_metrics(self):
        return {
            "backend": "memory",
            "sessions": {"ttl_seconds": 600},
            "queries": {"ttl_seconds": 120},
        }

    async def get_bot_stats(self):
        async def _banned_count():
            return await self.banned_col.count_documents({}) if self.banned_col is not None else 0

        async def _control_count(label, awaitable):
            cache = getattr(self, "_operations_stats_cache", {})
            try:
                async with asyncio.timeout(SHARD_OPERATION_TIMEOUT_SECONDS):
                    value = int(await awaitable)
                cache[label] = value
                self._operations_stats_cache = cache
                return value
            except Exception as exc:
                logger.warning(
                    "Analytics using last-known %s count error_type=%s",
                    label,
                    type(exc).__name__,
                )
                return int(cache.get(label, 0))

        async def _cluster_stats(i, db_instance):
            if i not in self.readable_shard_indices():
                snapshot = self.shard_health_snapshot()
                cached_size = snapshot[i].get("size_mb") if i < len(snapshot) else None
                count_cache = getattr(self, "_cluster_file_count_cache", {})
                return i + 1, int(count_cache.get(i, 0)), cached_size
            try:
                async with asyncio.timeout(SHARD_OPERATION_TIMEOUT_SECONDS):
                    files_in_db = await self.file_cols[i].estimated_document_count()
                count_cache = getattr(self, "_cluster_file_count_cache", {})
                count_cache[i] = files_in_db
                self._cluster_file_count_cache = count_cache
                async with asyncio.timeout(SHARD_OPERATION_TIMEOUT_SECONDS):
                    size = await self.get_db_size(db_instance)
                self.mark_shard_reachable(i, "analytics_ok")
                return i + 1, files_in_db, size
            except TimeoutError:
                snapshot = self.shard_health_snapshot()
                cached_size = snapshot[i].get("size_mb") if i < len(snapshot) else None
                count_cache = getattr(self, "_cluster_file_count_cache", {})
                logger.warning("Analytics timed out on Cluster %s; using last-known values", i + 1)
                return i + 1, int(count_cache.get(i, 0)), cached_size
            except Exception as exc:
                self.mark_shard_error(i, exc)
                snapshot = self.shard_health_snapshot()
                cached_size = snapshot[i].get("size_mb") if i < len(snapshot) else None
                count_cache = getattr(self, "_cluster_file_count_cache", {})
                return i + 1, int(count_cache.get(i, 0)), cached_size

        total_users, total_banned, total_groups, *cluster_stats = await asyncio.gather(
            _control_count("users", self.get_user_count()),
            _control_count("banned", _banned_count()),
            _control_count("groups", self.get_group_count()),
            *[_cluster_stats(i, db_instance) for i, db_instance in enumerate(self.dbs)],
        )

        total_files = sum(files for _, files, _ in cluster_stats)
        self._file_count_cache = (time.time(), total_files)
        db_sizes = [(idx, size) for idx, _, size in cluster_stats]
        return total_users, total_banned, total_files, db_sizes, total_groups

    async def reset_database(self):
        # Avoid starting a cross-cluster destructive operation when one of the
        # targets is already unreachable.
        await asyncio.gather(*[db_instance.command("ping") for db_instance in self.dbs])
        if self.users_col is not None:
            await self.users_col.drop()
        if self.banned_col is not None:
            await self.banned_col.drop()
        for col in self.file_cols:
            await col.drop()
        if self.registry_col is not None:
            await self.registry_col.drop()
        if getattr(self, "analytics_col", None) is not None:
            await self.analytics_col.delete_one({"_id": "files_by_language"})
        # Recreate uniqueness indexes immediately so a reset cannot leave a
        # running bot accepting duplicate file IDs.
        await self.ensure_indexes()
        self._invalidate_file_count()
        return True

    async def close(self):
        """Close all MongoDB clients during a graceful shutdown."""
        for client in self.clients:
            await client.close()
