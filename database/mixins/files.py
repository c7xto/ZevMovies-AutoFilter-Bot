"""File storage and the cross-cluster file registry."""

import asyncio
import logging
import time
from pymongo import InsertOne, UpdateOne
from pymongo.errors import BulkWriteError, DuplicateKeyError
from database.shard_router import CAPACITY_LIMIT_MB, is_capacity_error
from database.mongo_config import AllClustersFullError, SHARD_OPERATION_TIMEOUT_SECONDS
from database.search_text import (
    deduplicate_file_batch,
    language_tags_for_name,
    normalize_file_name,
    search_tokens_for_name,
)
from database.duplicate_spool import registry_identity_document, telegram_file_identity
from database.file_bot import current_file_bot

logger = logging.getLogger("database.db")


class FilesMixin:
    async def registry_needs_migration(self):
        """Detect the dangerous upgrade case: old files but no registry."""
        if self.registry_col is None:
            return False
        # An interrupted tools/rebuild_registry.py leaves its checkpoint
        # behind: the registry is then only partly rebuilt and unsafe to use.
        main_db = getattr(self, "main_db", None)
        if main_db is not None and await main_db["_migration_checkpoints"].find_one(
            {"_id": "rebuild_registry_v1"}, {"_id": 1}
        ):
            return True
        if await self.registry_col.count_documents({}, limit=1):
            return False

        async def _has_file(col):
            try:
                return await col.find_one({}, {"_id": 1}) is not None
            except Exception:
                return False

        return any(await asyncio.gather(*[_has_file(col) for col in self.file_cols]))

    async def save_file(self, media):
        file_id = getattr(media, "file_id", "")
        file_unique_id = getattr(media, "file_unique_id", "") or ""
        file_name = normalize_file_name(getattr(media, "file_name", ""))
        file_size = getattr(media, "file_size", 0)
        mime_type = getattr(media, "mime_type", "")
        if not file_id or not file_name:
            return False, "Invalid media"

        # Centralized registry is the single source of truth for cross-cluster
        # uniqueness — one atomic insert instead of an O(clusters) fan-out.
        # A DuplicateKeyError here means the file_id is already claimed,
        # whether by another cluster or a concurrent save_file() call.
        reservation_created = False
        physical_present = False
        if self.registry_col is not None:
            try:
                reservation = registry_identity_document(file_id, file_unique_id)
                await self.registry_col.insert_one(reservation)
                reservation_created = True
            except DuplicateKeyError:
                return False, "Duplicate"

        file_doc = {
            "file_id": file_id,
            "file_name": file_name,
            "search_tokens": search_tokens_for_name(file_name, stored=True),
            "language_tags": language_tags_for_name(file_name),
            "file_size": file_size,
            "mime_type": mime_type,
        }
        if file_unique_id:
            file_doc["file_unique_id"] = file_unique_id
        if current_file_bot():
            file_doc["file_bot"] = current_file_bot()
        try:
            router = getattr(self, "shard_router", None)
            candidates = router.candidates() if router is not None else range(len(self.file_cols))
            for i in candidates:
                col = self.file_cols[i]
                try:
                    size = await self.get_db_size(self.dbs[i])
                except Exception as exc:
                    logger.warning(
                        "Cluster %s capacity check failed for %s: %s",
                        i + 1,
                        file_id,
                        type(exc).__name__,
                    )
                    continue
                if size >= CAPACITY_LIMIT_MB:
                    if router is not None:
                        router.record_size(i, size)
                    continue

                try:
                    result = await col.insert_one(file_doc)
                except DuplicateKeyError:
                    existing = await col.find_one({"file_id": file_id}, {"_id": 1})
                    if not existing:
                        continue
                    physical_present = True
                    if self.registry_col is not None:
                        try:
                            await self.registry_col.update_one(
                                {"file_id": file_id},
                                {
                                    "$set": {
                                        "cluster": i + 1,
                                        "movie_id": str(existing["_id"]),
                                        "location_pending": False,
                                    }
                                },
                            )
                        except Exception as exc:
                            logger.warning(
                                "Registry location repair deferred for %s: %s",
                                file_id,
                                type(exc).__name__,
                            )
                    return False, "Duplicate"
                except Exception as exc:
                    if router is not None:
                        router.mark_error(i, exc)
                    logger.warning(
                        "Cluster %s insert failed for %s: %s",
                        i + 1,
                        file_id,
                        type(exc).__name__,
                    )
                    continue

                physical_present = True
                if self.registry_col is not None:
                    try:
                        await self.registry_col.update_one(
                            {"file_id": file_id},
                            {
                                "$set": {
                                    "cluster": i + 1,
                                    "movie_id": str(result.inserted_id),
                                    "location_pending": False,
                                }
                            },
                        )
                    except Exception as exc:
                        logger.warning(
                            "Registry location update deferred for %s: %s",
                            file_id,
                            type(exc).__name__,
                        )
                self._invalidate_file_count()
                await self.increment_language_counters([file_doc], 1)
                return True, f"Saved to Cluster {i + 1}"
            if router is None or router.all_full():
                return False, "All clusters full"
            # A shard that is merely unavailable or unmeasured is retryable.
            return False, "No movie shard could accept the file right now; retry later"
        finally:
            if reservation_created and not physical_present:
                await self._release_registry_ids([file_id])

    async def reconcile_registry_locations(self, limit=250):
        """Repair registry locations with one bounded query per movie shard.

        The former per-row fan-out issued up to ``limit × shards`` MongoDB
        lookups every health cycle. A 250-row repair over four shards meant
        roughly 1,000 small queries. This batches the same non-destructive
        repair into one registry read, one lookup per readable shard and one
        unordered registry write.
        """
        if self.registry_col is None:
            return {"checked": 0, "repaired": 0, "unresolved": 0}
        cursor = self.registry_col.find(
            {"location_pending": True},
            {"_id": 1, "file_id": 1},
        ).limit(max(1, int(limit)))
        registry_docs = [document async for document in cursor]
        checked = len(registry_docs)
        file_ids = list(
            dict.fromkeys(
                document.get("file_id") for document in registry_docs if document.get("file_id")
            )
        )
        if not file_ids:
            return {"checked": checked, "repaired": 0, "unresolved": checked}

        async def _lookup(index: int):
            try:
                async with asyncio.timeout(SHARD_OPERATION_TIMEOUT_SECONDS):
                    movie_cursor = self.file_cols[index].find(
                        {"file_id": {"$in": file_ids}},
                        {"_id": 1, "file_id": 1},
                    )
                    documents = [document async for document in movie_cursor]
                self.mark_shard_reachable(index, "registry_reconcile_ok")
                return index + 1, documents
            except TimeoutError:
                logger.warning("Registry batch lookup timed out on Cluster %s", index + 1)
                return index + 1, []
            except Exception as error:
                self.mark_shard_error(index, error)
                logger.warning(
                    "Registry batch lookup skipped Cluster %s error_type=%s",
                    index + 1,
                    type(error).__name__,
                )
                return index + 1, []

        readable = self.readable_shard_indices()
        lookup_results = await asyncio.gather(*[_lookup(index) for index in readable])
        locations = {}
        for cluster_number, movie_docs in lookup_results:
            for movie_doc in movie_docs:
                file_id = movie_doc.get("file_id")
                if file_id and file_id not in locations:
                    locations[file_id] = (cluster_number, str(movie_doc["_id"]))

        repairs = []
        for registry_doc in registry_docs:
            location = locations.get(registry_doc.get("file_id"))
            if not location:
                continue
            cluster_number, movie_id = location
            repairs.append(
                UpdateOne(
                    {"_id": registry_doc["_id"], "location_pending": True},
                    {
                        "$set": {
                            "cluster": cluster_number,
                            "movie_id": movie_id,
                            "location_pending": False,
                        }
                    },
                )
            )
        repaired = 0
        if repairs:
            result = await self.registry_col.bulk_write(repairs, ordered=False)
            repaired = int(result.modified_count)
        # An old claim with no row anywhere is left from a killed save; the
        # release itself re-checks every cluster and skips when one is down.
        hour_ago = time.time() - 3600
        stale = [
            doc["file_id"]
            for doc in registry_docs
            if doc.get("file_id") and doc["file_id"] not in locations
            and hasattr(doc["_id"], "generation_time") and doc["_id"].generation_time.timestamp() < hour_ago
        ]
        if stale:
            logger.warning("Releasing %s file claims without a stored row", len(stale))
            await self._release_registry_ids(stale)
        return {
            "checked": checked,
            "repaired": repaired,
            "unresolved": max(0, checked - repaired - len(stale)),
        }

    async def _registry_bulk_reserve(self, files: list) -> tuple:
        """Attempts to atomically reserve every file_id in the centralized
        registry via one ordered=False bulk insert. Returns (accepted_ids,
        duplicate_count) — duplicates are file_ids already claimed by another
        cluster or a prior call, and are silently excluded rather than
        treated as an error."""
        if not files:
            return [], 0
        if isinstance(files[0], dict):
            file_ids = [item["file_id"] for item in files]
            registry_docs = []
            for item in files:
                registry_docs.append(
                    registry_identity_document(
                        item["file_id"], item.get("file_unique_id") or ""
                    )
                )
        else:
            file_ids = list(files)
            registry_docs = [registry_identity_document(fid) for fid in file_ids]
        if self.registry_col is None:
            return file_ids, 0

        ops = [InsertOne(document) for document in registry_docs]
        try:
            await self.registry_col.bulk_write(ops, ordered=False)
            return file_ids, 0
        except BulkWriteError as bwe:
            write_errors = bwe.details.get("writeErrors", [])
            concern_errors = bwe.details.get("writeConcernErrors", [])
            if concern_errors:
                # The server may have applied some reservations, but did not
                # acknowledge them reliably. Remove only claims with no
                # physical file, then force the indexer to retry later.
                await self._release_registry_ids(file_ids)
                raise RuntimeError(f"Registry write concern failed: {concern_errors[:1]}") from bwe
            dup_indexes = {e["index"] for e in write_errors if e.get("code") == 11000}
            other_errors = [e for e in write_errors if e.get("code") != 11000]
            if other_errors:
                # Continuing would store files without a uniqueness claim.
                # Roll back reservations that did succeed, then fail so the
                # caller can retry the complete batch safely.
                failed_indexes = {e.get("index") for e in write_errors}
                reserved = [fid for idx, fid in enumerate(file_ids) if idx not in failed_indexes]
                if reserved:
                    try:
                        await self._release_registry_ids(reserved)
                    except Exception as rollback_error:
                        logger.error(
                            "Registry reservation rollback failed for %s IDs: %s",
                            len(reserved),
                            rollback_error,
                        )
                raise RuntimeError(
                    f"Registry reservation failed for {len(other_errors)} file(s): {other_errors[:1]}"
                ) from bwe
            accepted = [fid for idx, fid in enumerate(file_ids) if idx not in dup_indexes]
            return accepted, len(dup_indexes)

    async def _mark_registry_locations(self, docs: list, cluster_index: int):
        if not docs or self.registry_col is None:
            return
        ops = [
            UpdateOne(
                {"file_id": doc["file_id"]},
                {
                    "$set": {
                        "cluster": cluster_index + 1,
                        "movie_id": str(doc["_id"]),
                        "location_pending": False,
                    }
                },
            )
            for doc in docs
            if doc.get("file_id") and doc.get("_id")
        ]
        if ops:
            try:
                await self.registry_col.bulk_write(ops, ordered=False)
            except Exception as e:
                # Location is repairable metadata; the file_id reservation is
                # the actual uniqueness invariant and must remain claimed.
                logger.warning("Could not update registry location metadata: %s", e)

    async def save_files_bulk(self, files_list):
        if not files_list:
            return 0, 0

        # Normalize defensively here too. The bulk indexer already cleans its
        # input, but keeping the database boundary authoritative guarantees
        # every caller produces the same searchable identity.
        normalized_files = []
        for incoming in files_list:
            file_doc = dict(incoming)
            file_doc["file_name"] = normalize_file_name(file_doc.get("file_name", ""))
            file_doc["search_tokens"] = search_tokens_for_name(file_doc["file_name"], stored=True)
            file_doc["language_tags"] = language_tags_for_name(file_doc["file_name"])
            if not file_doc.get("file_unique_id"):
                file_doc.pop("file_unique_id", None)
            if current_file_bot():
                file_doc.setdefault("file_bot", current_file_bot())
            normalized_files.append(file_doc)

        # De-duplicate the incoming batch before reserving IDs. Filtering via
        # an accepted-id set after reservation reintroduced duplicate entries.
        unique_files, internal_duplicates = deduplicate_file_batch(normalized_files)

        accepted_ids, duplicates = await self._registry_bulk_reserve(unique_files)
        duplicates += internal_duplicates
        accepted_set = set(accepted_ids)
        new_files = [f for f in unique_files if f["file_id"] in accepted_set]

        if not new_files:
            return 0, duplicates
        try:
            return await self._store_reserved_files(new_files, duplicates)
        except BaseException:
            # Stopped or failed: claims without a stored row would make these
            # files look like duplicates for good. Rows that were stored keep theirs.
            try:
                await asyncio.shield(self._release_registry_ids([f["file_id"] for f in new_files]))
            except Exception as error:  # reconcile releases them later
                logger.warning("Claims of an unsaved batch not released yet: %s", type(error).__name__)
            raise

    async def _store_reserved_files(self, new_files, duplicates):
        saved_total = 0
        saved_documents = []
        remaining = new_files[:]
        router = getattr(self, "shard_router", None)
        candidates = router.candidates() if router is not None else range(len(self.file_cols))
        for i in candidates:
            col = self.file_cols[i]
            if not remaining:
                break
            size = await self.get_db_size(self.dbs[i])
            if size >= CAPACITY_LIMIT_MB:
                if router is not None:
                    router.record_size(i, size)
                continue
            try:
                result = await col.insert_many(remaining, ordered=False)
                inserted = []
                for doc, inserted_id in zip(remaining, result.inserted_ids):
                    stored = dict(doc)
                    stored["_id"] = inserted_id
                    inserted.append(stored)
                await self._mark_registry_locations(inserted, i)
                saved_total += len(inserted)
                saved_documents.extend(inserted)
                remaining = []
            except BulkWriteError as bwe:
                if router is not None and is_capacity_error(bwe):
                    router.mark_error(i, bwe)
                errors = bwe.details.get("writeErrors", [])
                failed_indexes = {err.get("index") for err in errors}
                successful = [doc for idx, doc in enumerate(remaining) if idx not in failed_indexes]

                # PyMongo normally adds generated _ids to input documents
                # before the write. Query only as a fallback (also useful for
                # alternate/fake collection implementations).
                if successful:
                    stored_docs = [doc for doc in successful if doc.get("_id")]
                    if len(stored_docs) != len(successful):
                        try:
                            stored_docs = await col.find(
                                {"file_id": {"$in": [doc["file_id"] for doc in successful]}},
                                {"_id": 1, "file_id": 1},
                            ).to_list(length=len(successful))
                        except Exception as e:
                            logger.warning("Could not read inserted IDs for registry metadata: %s", e)
                            stored_docs = []
                    await self._mark_registry_locations(stored_docs, i)
                    saved_total += len(successful)
                    saved_documents.extend(successful)

                retry = []
                for err in errors:
                    idx = err.get("index")
                    if idx is None or idx >= len(remaining):
                        continue
                    doc = remaining[idx]
                    if err.get("code") == 11000:
                        # The row already exists physically; repair registry
                        # metadata and treat it as a duplicate, not an unsaved file.
                        existing = await col.find_one({"file_id": doc["file_id"]}, {"_id": 1, "file_id": 1})
                        if existing:
                            await self._mark_registry_locations([existing], i)
                            duplicates += 1
                            continue
                    retry.append(doc)
                remaining = retry
                logger.warning(
                    f"Cluster {i + 1} bulk insert: {len(successful)} saved, "
                    f"{len(retry)} retryable, {len(errors) - len(retry)} duplicate(s)"
                )
            except Exception as e:
                if router is not None:
                    router.mark_error(i, e)
                if "space quota" in str(e).lower() or "over your space" in str(e).lower():
                    logger.error(f"Cluster {i + 1} FULL — add another database (next free DATABASE_URI_N) to .env")
                else:
                    logger.warning(f"Cluster {i + 1} bulk insert partial failure: {e}")

        if remaining:
            # Every cluster was either at its safety margin or rejected the
            # insert — this batch is genuinely unstorable right now. Raise
            # instead of returning (0, duplicates) so callers can't mistake
            # "database full" for "everything was a duplicate".
            if router is None or router.all_full():
                raise AllClustersFullError(len(remaining), duplicates)
            # Some shard is only unavailable, unmeasured or timed out: the
            # caller should retry with backoff, not report a full database.
            raise RuntimeError(
                f"No movie shard could accept {len(remaining)} file(s) right now "
                "(unavailable or capacity unknown); retry later"
            )

        if saved_total:
            self._invalidate_file_count()
            await self.increment_language_counters(saved_documents, 1)
        return saved_total, duplicates

    async def rebind_files(self, files: list, bot_id: str) -> tuple:
        """Point existing rows at ``bot_id``'s file_ids (after a bot switch).

        Each incoming file is matched to its registry row by the
        bot-independent ``file_unique_id`` or ``telegram_identity``. The movie
        row is updated first (file_id, file_bot, source message; the
        ``needs_rebind`` mark is cleared), then the registry's file_id, so a
        retry after a partial failure converges. Returns ``(rebound,
        already_current, unmatched_files)``; unmatched files are new and can
        be saved normally."""
        if not files:
            return 0, 0, []
        items = [
            (item, item.get("file_unique_id") or "", telegram_file_identity(item["file_id"]))
            for item in files
        ]
        unique_ids = [uid for _, uid, _ in items if uid]
        identities = [tid for _, _, tid in items if tid]
        registry = {}
        if self.registry_col is not None and (unique_ids or identities):
            clauses = []
            if unique_ids:
                clauses.append({"file_unique_id": {"$in": unique_ids}})
            if identities:
                clauses.append({"telegram_identity": {"$in": identities}})
            cursor = self.registry_col.find(
                {"$or": clauses},
                {"file_id": 1, "file_unique_id": 1, "telegram_identity": 1, "cluster": 1},
            )
            async for document in cursor:
                for key in (document.get("file_unique_id"), document.get("telegram_identity")):
                    if key:
                        registry.setdefault(key, document)

        rebound = current = 0
        unmatched = []
        seen = set()
        shard_ops = {}
        registry_ops = []
        for item, uid, tid in items:
            document = registry.get(uid) or registry.get(tid)
            if document is None:
                unmatched.append(item)
                continue
            if document["_id"] in seen:
                current += 1  # the same media posted twice: keep the first copy
                continue
            seen.add(document["_id"])
            old_id, new_id = document["file_id"], item["file_id"]
            fields = {"file_id": new_id, "file_bot": str(bot_id)}
            for key in ("source_chat_id", "source_message_id"):
                if item.get(key) is not None:
                    fields[key] = item[key]
            operation = UpdateOne(
                {"file_id": old_id}, {"$set": fields, "$unset": {"needs_rebind": ""}}
            )
            cluster = document.get("cluster")
            if isinstance(cluster, int) and 1 <= cluster <= len(self.file_cols):
                targets = [cluster - 1]
            else:
                targets = range(len(self.file_cols))
            for index in targets:
                shard_ops.setdefault(index, []).append(operation)
            if old_id == new_id:
                current += 1
            else:
                registry_ops.append((document["_id"], new_id, targets))

        # Any shard failure raises before the registry moves, so the caller
        # retries the whole batch instead of leaving a half-rebound row.
        for index, operations in shard_ops.items():
            await self.file_cols[index].bulk_write(operations, ordered=False)

        # Move the registry only for rows that really carry the new file_id
        # now; a registry entry whose movie row was not found stays as it is.
        verified = set()
        new_ids = [new_id for _, new_id, _ in registry_ops]
        for index in {index for _, _, targets in registry_ops for index in targets}:
            cursor = self.file_cols[index].find({"file_id": {"$in": new_ids}}, {"file_id": 1})
            verified.update([document["file_id"] async for document in cursor])
        updates = []
        for registry_id, new_id, _ in registry_ops:
            if new_id in verified:
                updates.append(UpdateOne({"_id": registry_id}, {"$set": {"file_id": new_id}}))
            else:
                logger.warning("Rebind skipped registry %s: no movie row matched its file_id", registry_id)
        if updates:
            await self.registry_col.bulk_write(updates, ordered=False)
        rebound = len(updates)
        return rebound, current, unmatched

    async def _release_registry_ids(self, file_ids, batch_size=500):
        """Release registry claims only when no physical row remains.

        This keeps deletes, purges, duplicate cleanup and automatic broken-file
        removal consistent with the cross-cluster uniqueness registry.
        """
        if self.registry_col is None:
            return
        ids = list(dict.fromkeys(fid for fid in file_ids if fid))
        for start in range(0, len(ids), batch_size):
            chunk = ids[start : start + batch_size]
            present_sets = await asyncio.gather(
                *[col.distinct("file_id", {"file_id": {"$in": chunk}}) for col in self.file_cols],
                return_exceptions=True,
            )
            errors = [value for value in present_sets if isinstance(value, Exception)]
            if errors:
                # Never release a uniqueness claim when an unavailable cluster
                # prevents us from proving that no physical copy remains.
                logger.warning(
                    "Registry cleanup deferred for %s file(s): %s cluster check(s) failed",
                    len(chunk),
                    len(errors),
                )
                continue
            present = {fid for values in present_sets for fid in values}
            orphaned = [fid for fid in chunk if fid not in present]
            if orphaned:
                await self.registry_col.delete_many({"file_id": {"$in": orphaned}})

    async def _reconcile_registry_file_ids(self, file_ids: list[str]):
        """Remove stale claims and point surviving claims at a real movie row."""
        if self.registry_col is None:
            return
        unique_ids = list(dict.fromkeys(file_id for file_id in file_ids if file_id))
        if not unique_ids:
            return

        last_error = None
        for attempt in range(1, 4):
            try:
                locations = {}
                for cluster_index, col in enumerate(self.file_cols, 1):
                    cursor = col.find(
                        {"file_id": {"$in": unique_ids}},
                        {"_id": 1, "file_id": 1},
                    )
                    async for document in cursor:
                        file_id = document.get("file_id")
                        if file_id and file_id not in locations:
                            locations[file_id] = (
                                cluster_index,
                                str(document["_id"]),
                            )

                stale_ids = [file_id for file_id in unique_ids if file_id not in locations]
                if stale_ids:
                    await self.registry_col.delete_many({"file_id": {"$in": stale_ids}})
                repairs = [
                    UpdateOne(
                        {"file_id": file_id},
                    {
                        "$set": {
                            "cluster": cluster,
                            "movie_id": movie_id,
                            "location_pending": False,
                        }
                    },
                        upsert=True,
                    )
                    for file_id, (cluster, movie_id) in locations.items()
                ]
                if repairs:
                    await self.registry_col.bulk_write(repairs, ordered=False)
                return
            except Exception as error:
                last_error = error
                if attempt < 3:
                    await asyncio.sleep(attempt)
        raise RuntimeError("Registry repair failed after verified movie rows were processed") from last_error
