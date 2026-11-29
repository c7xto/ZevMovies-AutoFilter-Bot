"""Rebuild the operations ``file_registry`` from the movie rows actually stored.

Usage:
    python tools/rebuild_registry.py            # dry run: counts only
    python tools/rebuild_registry.py --apply    # clear and rebuild
    python tools/rebuild_registry.py --apply --restart   # ignore a saved checkpoint

Every configured shard must be reachable, otherwise nothing is touched. Each
shard is scanned in ``_id`` order in bounded batches. A checkpoint is kept in
``_migration_checkpoints`` so an interrupted ``--apply`` resumes where it stopped
(only the interrupted batch may be reported again as duplicates). Movie rows are
never changed. Rows whose file_id / file_unique_id / telegram_identity collide
with an already registered row are counted as duplicates, not errors.
"""

import argparse
import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pymongo.errors import BulkWriteError

from database.index_policy import ensure_required_unique_index

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("rebuild_registry")

CHECKPOINT_ID = "rebuild_registry_v1"
BATCH_SIZE = 2000


def registry_row(movie: dict, cluster: int) -> dict | None:
    """Registry row for one movie row, shaped exactly like save_file writes it."""
    from database.db import registry_identity_document

    file_id = movie.get("file_id")
    if not file_id:
        return None
    row = registry_identity_document(file_id, movie.get("file_unique_id") or "")
    row.update({"cluster": cluster, "movie_id": str(movie["_id"]), "location_pending": False})
    return row


async def rebuild_registry(
    registry_col, shard_cols, checkpoint_col=None, *, apply=False, batch_size=BATCH_SIZE,
    restart=False, after_clear=None,
) -> dict:
    stats = {"scanned": 0, "inserted": 0, "duplicates": 0, "skipped_no_file_id": 0}
    state = {}
    if apply and checkpoint_col is not None and not restart:
        state = await checkpoint_col.find_one({"_id": CHECKPOINT_ID}) or {}
    last_ids = dict(state.get("last_ids", {}))
    if apply and not state.get("cleared"):
        await registry_col.delete_many({})
        if after_clear is not None:
            await after_clear(registry_col)
        last_ids = {}
        if checkpoint_col is not None:
            await checkpoint_col.replace_one(
                {"_id": CHECKPOINT_ID}, {"_id": CHECKPOINT_ID, "cleared": True, "last_ids": {}},
                upsert=True,
            )

    for index, col in enumerate(shard_cols):
        cluster = index + 1
        last_id = last_ids.get(str(cluster))
        while True:
            query = {"_id": {"$gt": last_id}} if last_id is not None else {}
            movies = await col.find(
                query, {"file_id": 1, "file_unique_id": 1}
            ).sort("_id", 1).limit(batch_size).to_list(length=batch_size)
            if not movies:
                break
            last_id = movies[-1]["_id"]
            rows = []
            for movie in movies:
                stats["scanned"] += 1
                row = registry_row(movie, cluster)
                if row is None:
                    stats["skipped_no_file_id"] += 1
                else:
                    rows.append(row)
            if apply and rows:
                try:
                    await registry_col.insert_many(rows, ordered=False)
                    stats["inserted"] += len(rows)
                except BulkWriteError as error:
                    errors = error.details.get("writeErrors", [])
                    if any(item.get("code") != 11000 for item in errors):
                        raise
                    stats["duplicates"] += len(errors)
                    stats["inserted"] += len(rows) - len(errors)
            elif rows:
                stats["inserted"] += len(rows)  # dry run: rows that would be written
            if apply and checkpoint_col is not None:
                last_ids[str(cluster)] = last_id
                await checkpoint_col.update_one(
                    {"_id": CHECKPOINT_ID}, {"$set": {f"last_ids.{cluster}": last_id}}
                )
            logger.info("Cluster %s: %s scanned so far (total)", cluster, f"{stats['scanned']:,}")
    if apply and checkpoint_col is not None:
        await checkpoint_col.delete_one({"_id": CHECKPOINT_ID})
    return stats


async def _prepare_indexes(registry_col):
    indexes = await registry_col.index_information()
    for name, spec in indexes.items():
        if spec.get("key") == [("file_id", 1)] and spec.get("unique") is not True:
            await registry_col.drop_index(name)
    await ensure_required_unique_index(registry_col, "file_id", "file_registry.file_id")
    for field in ("file_unique_id", "telegram_identity"):
        await registry_col.create_index(field, unique=True, sparse=True, name=f"{field}_unique")


async def main():
    from database.db import db

    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Clear and rebuild; default is a dry run.")
    parser.add_argument("--restart", action="store_true", help="Ignore a saved checkpoint.")
    args = parser.parse_args()
    lock = None
    if args.apply:
        # Same lock as bot.py: refuse to rebuild under a running bot.
        from pathlib import Path

        from plugins.process_lock import ProcessLockError, acquire_process_lock

        root = Path(__file__).resolve().parent.parent
        try:
            lock = acquire_process_lock(Path(os.getenv("SESSION_WORKDIR") or root / "runtime"))
        except ProcessLockError as error:
            sys.exit(f"Refusing to run: the bot is running or its lock is unavailable ({error}).")
    try:
        if not db.file_cols or db.registry_col is None:
            sys.exit("No movie shards or operations database configured.")
        expected = sum(1 for key in ("DATABASE_URI", *(f"DATABASE_URI_{n}" for n in range(2, 6))) if os.getenv(key))
        probes = await asyncio.gather(
            *[item.command("ping") for item in db.dbs], return_exceptions=True
        )
        down = [i + 1 for i, probe in enumerate(probes) if isinstance(probe, BaseException)]
        if down or len(db.dbs) != expected:
            sys.exit(f"Refusing to run: shard(s) {down or 'init failed'} unreachable; a partial registry is unsafe.")
        stats = await rebuild_registry(
            db.registry_col, db.file_cols, db.main_db["_migration_checkpoints"],
            apply=args.apply, restart=args.restart, after_clear=_prepare_indexes,
        )
        logger.info("%s: %s", "Rebuilt" if args.apply else "Dry run (would write)", stats)
        if not args.apply:
            logger.info("Dry run only; collisions are reported by --apply.")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
