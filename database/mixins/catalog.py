"""File lookup, edits, language analytics, duplicate groups and purges."""

import asyncio
import logging
from datetime import datetime, timezone
from bson.objectid import ObjectId
from database.local_state import local_state
from database.search_text import (
    ANALYTICS_LANGUAGES,
    language_tags_for_name,
    normalize_file_name,
    search_tokens_for_name,
)

logger = logging.getLogger("database.db")


class CatalogMixin:
    async def admin_search_files(self, query, limit=20):
        words = search_tokens_for_name(query)[:12]
        if not words:
            return []
        mongo_query = {"search_tokens": {"$all": words}}

        async def _search_cluster(i, col):
            try:
                docs = []
                async with asyncio.timeout(5.0):
                    cursor = col.find(mongo_query).limit(limit).max_time_ms(4500)
                    async for doc in cursor:
                        doc["_cluster"] = i + 1
                        docs.append(doc)
                self.mark_shard_reachable(i, "admin_search_ok")
                return docs
            except TimeoutError:
                logger.warning("Admin search skipped slow Cluster %s", i + 1)
                return []
            except Exception as exc:
                self.mark_shard_error(i, exc)
                logger.warning(
                    "Admin search skipped Cluster %s error_type=%s",
                    i + 1,
                    type(exc).__name__,
                )
                return []

        readable = self.readable_shard_indices()
        cluster_results = await asyncio.gather(
            *[_search_cluster(i, self.file_cols[i]) for i in readable]
        )
        results = [doc for docs in cluster_results for doc in docs]
        return results[:limit]

    async def delete_file_by_obj_id(self, file_obj_id):
        try:
            obj_id = ObjectId(file_obj_id)
        except Exception:
            return False
        for index in self.readable_shard_indices():
            col = self.file_cols[index]
            try:
                doc = await col.find_one({"_id": obj_id}, {"file_id": 1, "file_name": 1})
            except Exception as e:
                logger.warning("File lookup failed during delete: %s", e)
                continue
            if not doc:
                continue
            try:
                result = await col.delete_one({"_id": obj_id})
            except Exception as e:
                logger.warning("File delete failed: %s", e)
                continue
            if result.deleted_count > 0:
                await self._release_registry_ids([doc.get("file_id")])
                await self.increment_language_counters([doc], -1)
                self._invalidate_file_count()
                return True
        return False

    async def update_file_name(self, file_obj_id, new_name):
        try:
            obj_id = ObjectId(file_obj_id)
        except Exception:
            return False
        normalized_name = normalize_file_name(new_name)
        for index in self.readable_shard_indices():
            col = self.file_cols[index]
            try:
                existing = await col.find_one({"_id": obj_id}, {"file_name": 1})
                result = await col.update_one(
                    {"_id": obj_id},
                    {
                        "$set": {
                            "file_name": normalized_name,
                            "search_tokens": search_tokens_for_name(normalized_name, stored=True),
                            "language_tags": language_tags_for_name(normalized_name),
                        }
                    },
                )
            except Exception as exc:
                self.mark_shard_error(index, exc)
                continue
            if result.matched_count > 0:
                if existing:
                    await self.increment_language_counters([existing], -1)
                await self.increment_language_counters(
                    [{"file_name": normalized_name}], 1
                )
                self._invalidate_file_count()
                return True
        return False

    async def get_files_by_language(self):
        if self.analytics_col is None:
            raise RuntimeError("Analytics counters collection is unavailable")
        document = await self.analytics_col.find_one({"_id": "files_by_language"})
        counts = (document or {}).get("counts", {})
        return {language: max(0, int(counts.get(language, 0))) for language in ANALYTICS_LANGUAGES}

    async def analytics_counters_ready(self) -> bool:
        return bool(
            self.analytics_col is not None
            and await self.analytics_col.find_one(
                {"_id": "files_by_language"}, {"_id": 1}
            )
        )

    async def increment_language_counters(self, documents, direction: int):
        """Atomically maintain language totals as file rows change."""
        if getattr(self, "analytics_col", None) is None or not documents or not direction:
            return
        deltas = {}
        for document in documents:
            tags = document.get("language_tags")
            if tags is None:
                tags = language_tags_for_name(document.get("file_name", ""))
            for tag in set(tags):
                if tag in ANALYTICS_LANGUAGES:
                    deltas[f"counts.{tag}"] = deltas.get(f"counts.{tag}", 0) + int(direction)
        if not deltas:
            return
        try:
            await self.analytics_col.update_one(
                {"_id": "files_by_language"},
                {
                    "$inc": deltas,
                    "$set": {"updated_at": datetime.now(timezone.utc)},
                    "$setOnInsert": {"created_at": datetime.now(timezone.utc)},
                },
                upsert=True,
            )
        except Exception as exc:
            # A completed movie-row write must not be reported as failed just
            # because its derived analytics counter could not be updated.
            # Mark the projection dirty so maintenance can rebuild it with
            # tools/migrate_search_tokens.py --apply.
            logger.warning("Language analytics counter update deferred: %s", exc)
            try:
                await local_state.set_json(
                    "analytics:files_by_language:dirty",
                    {
                        "dirty": True,
                        "recorded_at": datetime.now(timezone.utc).isoformat(),
                    },
                    ttl=86400,
                )
            except Exception:
                logger.debug("Could not record the analytics dirty marker", exc_info=True)

    async def replace_language_counters(self, counts: dict):
        if self.analytics_col is None:
            raise RuntimeError("Analytics counters collection is unavailable")
        normalized = {
            language: max(0, int(counts.get(language, 0)))
            for language in ANALYTICS_LANGUAGES
        }
        await self.analytics_col.replace_one(
            {"_id": "files_by_language"},
            {
                "_id": "files_by_language",
                "counts": normalized,
                "rebuilt_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            },
            upsert=True,
        )

    async def find_duplicate_files(self):
        """Compatibility wrapper returning the report's bounded group list."""
        return (await self.scan_duplicate_report())["groups"]

    async def get_duplicate_group(self, group_key: str):
        group = await local_state.get_json("duplicate-group", group_key)
        if group is None:
            groups = await self.find_duplicate_files()
            group = next((item for item in groups if item.get("key") == group_key), None)
        return group

    async def delete_duplicate_group(self, group_key: str):
        raise RuntimeError("Individual deletion is disabled. Use verified exact cleanup.")

    async def delete_duplicates_all(self, progress_callback=None):
        """Compatibility wrapper for strict Telegram-identity cleanup only."""
        return await self.delete_verified_duplicates(progress_callback)

    async def purge_by_pattern(self, pattern):
        deleted_total = 0
        for col in self.file_cols:
            try:
                batch = []
                cursor = col.find(
                    {"file_name": {"$regex": pattern, "$options": "i"}},
                    {"file_id": 1, "file_name": 1, "language_tags": 1},
                )
                async for doc in cursor:
                    batch.append(doc)
                    if len(batch) >= 1000:
                        deleted_total += await self._purge_batch(col, batch)
                        batch = []
                if batch:
                    deleted_total += await self._purge_batch(col, batch)
            except Exception as e:
                logger.warning("Pattern purge skipped an unavailable cluster: %s", e)
        if deleted_total:
            self._invalidate_file_count()
        return deleted_total

    async def _purge_batch(self, col, documents):
        """Delete exactly these rows: one added meanwhile keeps its registry claim."""
        result = await col.delete_many({"_id": {"$in": [doc["_id"] for doc in documents]}})
        if result.deleted_count:
            await self.increment_language_counters(documents[: result.deleted_count], -1)
        await self._release_registry_ids([doc["file_id"] for doc in documents if doc.get("file_id")])
        return result.deleted_count

    async def sample_names_by_pattern(self, pattern, limit=4):
        """A few matching names from every cluster, for the cleanup preview."""
        names = []
        for col in self.file_cols:
            try:
                cursor = col.find({"file_name": {"$regex": pattern, "$options": "i"}}, {"file_name": 1}).limit(limit)
                names += [doc["file_name"] async for doc in cursor]
            except Exception:
                pass
        return names

    async def count_by_pattern(self, pattern):
        total = 0
        for col in self.file_cols:
            try:
                total += await col.count_documents({"file_name": {"$regex": pattern, "$options": "i"}})
            except Exception as error:
                logger.warning("Pattern count misses a cluster: %s", type(error).__name__)
        return total

    async def get_file(self, file_obj_id):
        try:
            obj_id = ObjectId(file_obj_id)
        except Exception:
            return None

        async def _bounded_find(collection, query, timeout_seconds, shard_index=None):
            try:
                async with asyncio.timeout(timeout_seconds):
                    document = await collection.find_one(
                        query, max_time_ms=max(100, int(timeout_seconds * 800))
                    )
                if shard_index is not None:
                    self.mark_shard_reachable(shard_index, "file_lookup_ok")
                return document
            except TimeoutError:
                return None
            except Exception as exc:
                if shard_index is not None:
                    self.mark_shard_error(shard_index, exc)
                logger.warning(
                    "Bounded file lookup failed error_type=%s",
                    type(exc).__name__,
                )
                return None

        registry_doc = None
        if self.registry_col is not None:
            registry_doc = await _bounded_find(self.registry_col, {"movie_id": str(obj_id)}, 1.5)
        if registry_doc:
            cluster_number = registry_doc.get("cluster")
            if isinstance(cluster_number, int) and 1 <= cluster_number <= len(self.file_cols):
                shard_index = cluster_number - 1
                if shard_index not in self.readable_shard_indices():
                    doc = None
                else:
                    doc = await _bounded_find(
                        self.file_cols[shard_index], {"_id": obj_id}, 2.5, shard_index
                    )
                if doc:
                    return doc

        async def _fallback(shard_index, collection):
            document = await _bounded_find(collection, {"_id": obj_id}, 3.0, shard_index)
            return shard_index + 1, document

        readable = self.readable_shard_indices()
        lookups = await asyncio.gather(
            *[_fallback(index, self.file_cols[index]) for index in readable]
        )
        found = next(
            (
                (cluster, document)
                for cluster, document in lookups
                if document
            ),
            None,
        )
        if found is None:
            return None

        cluster_number, document = found
        if self.registry_col is not None and document.get("file_id"):
            try:
                async with asyncio.timeout(2.0):
                    await self.registry_col.update_one(
                        {"file_id": document["file_id"]},
                        {
                            "$set": {
                                "cluster": cluster_number,
                                "movie_id": str(document["_id"]),
                            }
                        },
                    )
            except Exception as exc:
                logger.warning(
                    "Registry lookup repair deferred file_id=%s error_type=%s",
                    document.get("file_id"),
                    type(exc).__name__,
                )
        return document

    async def mark_file_needs_rebind(self, file_id) -> bool:
        """Hide a row whose file_id Telegram refused, without deleting it.

        A rebind run (bulk indexer) gives it a working file_id and clears
        the mark."""
        marked = 0
        for col in self.file_cols:
            try:
                result = await col.update_many({"file_id": file_id}, {"$set": {"needs_rebind": True}})
                marked += result.modified_count
            except Exception as error:
                logger.warning("needs_rebind mark skipped a cluster: %s", type(error).__name__)
        return marked > 0

    async def count_file_bots(self, bot_id) -> dict:
        """Rows whose file_id belongs to ``bot_id`` vs. all rows (readable shards)."""
        current = total = 0
        for index in self.readable_shard_indices():
            col = self.file_cols[index]
            try:
                current += await col.count_documents({"file_bot": str(bot_id)})
                total += await col.estimated_document_count()
            except Exception as error:
                logger.warning("file_bot count skipped Cluster %s: %s", index + 1, type(error).__name__)
        return {"current": current, "other": max(0, total - current), "total": total}

    async def delete_file_by_id(self, file_id):
        deleted = 0
        for col in self.file_cols:
            documents = []
            try:
                if hasattr(col, "find"):
                    documents = [
                        document
                        async for document in col.find(
                            {"file_id": file_id},
                            {"file_name": 1, "language_tags": 1},
                        )
                    ]
            except Exception as error:
                logger.warning(
                    "Language-counter lookup failed before file delete: %s",
                    type(error).__name__,
                )
            try:
                result = await col.delete_many({"file_id": file_id})
                deleted += result.deleted_count
                if result.deleted_count and documents:
                    await self.increment_language_counters(
                        documents[: result.deleted_count], -1
                    )
            except Exception as e:
                logger.warning("File-id delete skipped an unavailable cluster: %s", e)
        if deleted:
            await self._release_registry_ids([file_id])
            self._invalidate_file_count()
        return deleted > 0
