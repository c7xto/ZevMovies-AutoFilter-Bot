"""Indexer progress, failures and index tasks."""

import time
import logging
import secrets
from datetime import datetime, timezone
from pymongo import ReturnDocument

logger = logging.getLogger("database.db")


class IndexerMixin:
    async def record_index_failure(
        self,
        chat_id: int,
        start_id: int,
        end_id: int,
        stage: str,
        error: Exception,
        attempts: int,
    ):
        if self.index_failures_col is None:
            raise RuntimeError("Index failure collection is unavailable")
        failure_id = f"{chat_id}:{start_id}:{end_id}"
        await self.index_failures_col.update_one(
            {"_id": failure_id},
            {
                "$set": {
                    "chat_id": chat_id,
                    "start_id": start_id,
                    "end_id": end_id,
                    "stage": stage,
                    "error_type": type(error).__name__,
                    "attempts": attempts,
                    "status": "unresolved",
                    "updated_at": datetime.now(timezone.utc),
                },
                "$setOnInsert": {"created_at": datetime.now(timezone.utc)},
            },
            upsert=True,
        )

    async def resolve_index_failure(self, chat_id: int, start_id: int, end_id: int):
        if self.index_failures_col is not None:
            await self.index_failures_col.delete_one({"_id": f"{chat_id}:{start_id}:{end_id}"})

    async def get_index_progress(self, chat_id):
        if self.main_db is None:
            return 0
        data = await self.main_db["settings"].find_one({"_id": "index_progress"})
        return data.get(str(chat_id), 0) if data else 0

    async def clear_index_progress(self, chat_id=None):
        if self.main_db is None:
            return
        try:
            settings = self.main_db["settings"]
            if chat_id is None:
                await settings.delete_one({"_id": "index_progress"})
            else:
                keys = {str(chat_id): ""}
                keys.update(dict.fromkeys(await self._rebind_progress_keys(chat_id), ""))
                await settings.update_one({"_id": "index_progress"}, {"$unset": keys})
        except Exception as e:
            logger.warning(f"clear_index_progress failed: {e}")

    async def _rebind_progress_keys(self, chat_id) -> list:
        """Every bot's ``rebind:<bot id>:<chat>`` checkpoint for this chat."""
        data = await self.main_db["settings"].find_one({"_id": "index_progress"}) or {}
        suffix = f":{chat_id}"
        return [key for key in data if key.startswith("rebind:") and key.endswith(suffix)]

    async def clear_rebind_progress(self, chat_id) -> None:
        """Forget the rebind checkpoints of one chat so a rebind starts at 1."""
        if self.main_db is None:
            return
        keys = await self._rebind_progress_keys(chat_id)
        if keys:
            await self.main_db["settings"].update_one(
                {"_id": "index_progress"}, {"$unset": dict.fromkeys(keys, "")}
            )

    async def set_index_task(self, chat_id, state):
        if self.indexer_col is None:
            raise RuntimeError("Indexer task collection is unavailable")
        update = {"$set": {"state": state, "updated": time.time()}}
        if state == "queued":
            update["$unset"] = {"lock_token": "", "locked_until": ""}
        # Never create a task here: an old button would make one without its channel.
        result = await self.indexer_col.update_one({"_id": str(chat_id)}, update)
        if not result.acknowledged:
            raise RuntimeError("Indexer task update was not acknowledged")

    async def enqueue_index_task(
        self,
        chat_id: int,
        last_msg_id: int,
        start_id: int,
        admin_chat_id: int,
        status_message_id: int,
        requested_by: int,
        mode: str = "index",
    ):
        if self.indexer_col is None:
            raise RuntimeError("Indexer task collection is unavailable")
        now = time.time()
        await self.indexer_col.update_one(
            {"_id": str(chat_id)},
            {
                "$set": {
                    "mode": mode,
                    "chat_id": int(chat_id),
                    "last_msg_id": int(last_msg_id),
                    "start_id": int(start_id),
                    "admin_chat_id": int(admin_chat_id),
                    "status_message_id": int(status_message_id),
                    "requested_by": int(requested_by),
                    "state": "queued",
                    "updated": now,
                },
                "$setOnInsert": {"created": now},
                "$unset": {"lock_token": "", "locked_until": ""},
            },
            upsert=True,
        )

    async def claim_index_task(self, lease_seconds=90):
        if self.indexer_col is None:
            raise RuntimeError("Indexer task collection is unavailable")
        now = time.time()
        token = secrets.token_urlsafe(24)
        return await self.indexer_col.find_one_and_update(
            {
                "state": {"$in": ["queued", "running"]},
                "$or": [
                    {"locked_until": {"$exists": False}},
                    {"locked_until": {"$lte": now}},
                ],
            },
            {
                "$set": {
                    "state": "running",
                    "lock_token": token,
                    "locked_until": now + max(30, int(lease_seconds)),
                    "updated": now,
                }
            },
            sort=[("updated", 1)],
            return_document=ReturnDocument.AFTER,
        )

    async def renew_index_task(self, chat_id: int, lock_token: str, lease_seconds=90) -> bool:
        if self.indexer_col is None:
            return False
        result = await self.indexer_col.update_one(
            {"_id": str(chat_id), "lock_token": lock_token, "state": "running"},
            {
                "$set": {
                    "locked_until": time.time() + max(30, int(lease_seconds)),
                    "updated": time.time(),
                }
            },
        )
        return result.matched_count == 1

    async def release_index_task(self, chat_id: int, lock_token: str, state: str):
        if self.indexer_col is None:
            return False
        result = await self.indexer_col.update_one(
            {"_id": str(chat_id), "lock_token": lock_token},
            {
                "$set": {"state": state, "updated": time.time()},
                "$unset": {"lock_token": "", "locked_until": ""},
            },
        )
        return result.matched_count == 1

    async def get_index_task(self, chat_id):
        if self.indexer_col is None:
            return None
        try:
            doc = await self.indexer_col.find_one({"_id": str(chat_id)})
            return doc["state"] if doc else None
        except Exception as e:
            logger.warning(f"get_index_task failed: {e}")
            return None  # treat transient DB errors as "not stopped" — loop keeps trying

    async def get_index_task_document(self, chat_id):
        if self.indexer_col is None:
            return None
        return await self.indexer_col.find_one({"_id": str(chat_id)})

    async def clear_index_task(self, chat_id):
        if self.indexer_col is None:
            return
        await self.indexer_col.delete_one({"_id": str(chat_id)})

    async def clear_all_index_tasks(self):
        if self.indexer_col is None:
            return
        await self.indexer_col.delete_many({})

    async def recover_index_tasks_on_startup(self):
        """Requeue only expired worker leases while retaining checkpoints."""
        if self.indexer_col is None:
            return 0
        result = await self.indexer_col.update_many(
            {
                "state": "running",
                "$or": [
                    {"locked_until": {"$exists": False}},
                    {"locked_until": {"$lte": time.time()}},
                ],
            },
            {
                "$set": {
                    "state": "queued",
                    "recovered_at": time.time(),
                    "recovery_reason": "process_restart",
                },
                "$unset": {"lock_token": "", "locked_until": ""},
            },
        )
        return int(result.modified_count)

    async def get_stale_index_tasks(self, older_than_seconds=7200):
        if self.indexer_col is None:
            return []
        cutoff = time.time() - older_than_seconds
        cursor = self.indexer_col.find({"state": "running", "updated": {"$lt": cutoff}})
        return [doc async for doc in cursor]
