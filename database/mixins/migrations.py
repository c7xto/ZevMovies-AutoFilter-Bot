"""Data migrations between collections and clusters."""

import logging
from pymongo.errors import BulkWriteError
from database.shard_router import CAPACITY_LIMIT_MB

logger = logging.getLogger("database.db")


class MigrationsMixin:
    async def migrate_legacy_control_data(self):
        """Copy the small writable control plane off legacy cluster 1 once.

        Movie collections are deliberately excluded. Existing target records
        win, so a restart can never overwrite newer settings or counters with
        stale values from the read-only legacy database.
        """
        if self.main_db is None or self.legacy_main_db is None:
            return

        await self._migrate_to_dedicated_operations()

    @staticmethod
    async def _write_operations_migration_batch(
        target_col,
        operations,
        *,
        collection: str,
        source: str,
    ) -> tuple[int, int]:
        """Write one migration batch while safely merging registry identities.

        Legacy registry databases can contain the same Telegram file under
        different MongoDB ``_id`` values.  The dedicated registry correctly
        enforces unique Telegram identities, so those rows are merge conflicts,
        not fatal migration errors.  Unordered bulk writes already apply every
        non-conflicting operation; we preserve the existing target record and
        count only duplicate-key failures as merged conflicts.  Any other write
        error remains fatal.
        """
        try:
            result = await target_col.bulk_write(operations, ordered=False)
            return int(result.upserted_count), 0
        except BulkWriteError as exc:
            details = exc.details or {}
            write_errors = details.get("writeErrors") or []
            duplicate_only = bool(write_errors) and all(
                int(error.get("code", 0) or 0) == 11000 for error in write_errors
            )
            if collection != "file_registry" or not duplicate_only:
                raise

            conflicts = len(write_errors)
            inserted = int(details.get("nUpserted", 0) or 0)
            logger.info(
                "Operations migration %s/%s: preserved %s existing registry "
                "record(s) that matched a legacy identity",
                source,
                collection,
                f"{conflicts:,}",
            )
            return inserted, conflicts

    async def migrate_cluster(self, from_idx: int, to_idx: int, batch_size=100):
        """Moves every document from cluster from_idx to cluster to_idx.
        Each batch is only deleted from the source *after* it's confirmed
        copied to the destination — otherwise a file's file_id (already
        claimed in file_registry from when it was first saved) would end up
        physically duplicated across two clusters instead of moved, with no
        way to tell which copy is the "real" one."""
        if from_idx >= len(self.file_cols) or to_idx >= len(self.file_cols):
            return 0, 0
        to_size = await self.get_db_size(self.dbs[to_idx])
        if to_size >= CAPACITY_LIMIT_MB:
            return 0, -1

        migrated, skipped = 0, 0

        async def _flush(batch):
            nonlocal migrated, skipped
            if not batch:
                return
            docs = [entry["doc"] for entry in batch]
            try:
                await self.file_cols[to_idx].insert_many(docs, ordered=False)
                copied_src_ids = [entry["_id"] for entry in batch]
            except BulkWriteError as bwe:
                write_errors = bwe.details.get("writeErrors", [])
                failed_idx = {e["index"] for e in write_errors}
                copied_src_ids = [entry["_id"] for idx, entry in enumerate(batch) if idx not in failed_idx]
                skipped += len(failed_idx)
                if len(failed_idx) < len(write_errors):
                    logger.warning(
                        f"Migration batch: {len(write_errors)} write errors, {len(failed_idx)} unique docs failed"
                    )
            except Exception as e:
                logger.warning(f"Migration batch error: {e}")
                skipped += len(batch)
                return

            if copied_src_ids:
                copied_id_set = set(copied_src_ids)
                copied_file_ids = [
                    entry["doc"].get("file_id")
                    for entry in batch
                    if entry["_id"] in copied_id_set and entry["doc"].get("file_id")
                ]
                if copied_file_ids:
                    stored_docs = (
                        await self.file_cols[to_idx]
                        .find(
                            {"file_id": {"$in": copied_file_ids}},
                            {"_id": 1, "file_id": 1},
                        )
                        .to_list(length=len(copied_file_ids))
                    )
                    await self._mark_registry_locations(stored_docs, to_idx)
                try:
                    result = await self.file_cols[from_idx].delete_many({"_id": {"$in": copied_src_ids}})
                    migrated += result.deleted_count
                except Exception as e:
                    # Docs are now confirmed present in the destination but
                    # couldn't be removed from the source — they exist in
                    # both clusters until a retry cleans up the source.
                    logger.error(
                        f"Migration source-cleanup failed for {len(copied_src_ids)} doc(s) — now duplicated across clusters {from_idx + 1}/{to_idx + 1}: {e}"
                    )

        batch = []
        async for doc in self.file_cols[from_idx].find({}):
            src_id = doc.pop("_id")
            batch.append({"_id": src_id, "doc": doc})
            if len(batch) >= batch_size:
                await _flush(batch)
                batch = []
        await _flush(batch)

        if migrated:
            self._invalidate_file_count()
        return migrated, skipped
