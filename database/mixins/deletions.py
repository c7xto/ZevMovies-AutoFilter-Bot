"""Scheduled message deletions and dead letters."""

from datetime import datetime, timezone
from bson.objectid import ObjectId


class DeletionMixin:
    async def schedule_deletion(
        self,
        chat_id: int,
        message_id: int,
        delay_seconds: int,
        extra_message_ids=None,
        followup=None,
    ):
        """Persist an auto-delete job so it survives bot restarts.

        ``extra_message_ids`` are deleted together with ``message_id``;
        ``followup`` (e.g. ``{"kind": "get_file", "file_ref": id}``) is sent
        once the messages are gone.
        """
        if self.deletion_col is None:
            return False
        due_at = datetime.now(timezone.utc).timestamp() + max(0, int(delay_seconds))
        fields = {"due_at": due_at, "attempts": 0}
        if extra_message_ids:
            fields["extra_message_ids"] = [int(item) for item in extra_message_ids]
        if followup:
            fields["followup"] = dict(followup)
        await self.deletion_col.update_one(
            {"chat_id": chat_id, "message_id": message_id},
            {"$set": fields},
            upsert=True,
        )
        return True

    async def get_due_deletions(self, limit=100):
        if self.deletion_col is None:
            return []
        cursor = (
            self.deletion_col.find({"due_at": {"$lte": datetime.now(timezone.utc).timestamp()}})
            .sort("due_at", 1)
            .limit(limit)
        )
        return [doc async for doc in cursor]

    async def complete_deletion(self, job_id):
        if self.deletion_col is not None:
            await self.deletion_col.delete_one({"_id": job_id})

    async def retry_deletion(self, job_id, delay_seconds=60):
        if self.deletion_col is not None:
            await self.deletion_col.update_one(
                {"_id": job_id},
                {
                    "$inc": {"attempts": 1},
                    "$set": {"due_at": datetime.now(timezone.utc).timestamp() + delay_seconds},
                },
            )

    async def dead_letter_deletion(self, job: dict, error: Exception, permanent: bool):
        """Retain an undeletable job for operator inspection and retry."""
        if self.deletion_dead_letter_col is None or self.deletion_col is None:
            raise RuntimeError("deletion dead-letter storage is unavailable")
        failed_at = datetime.now(timezone.utc).timestamp()
        await self.deletion_dead_letter_col.update_one(
            {"_id": job["_id"]},
            {
                "$set": {
                    "chat_id": job["chat_id"],
                    "message_id": job["message_id"],
                    "attempts": int(job.get("attempts", 0)) + 1,
                    "original_due_at": job.get("due_at"),
                    "failed_at": failed_at,
                    "error_type": type(error).__name__,
                    "error": str(error)[:500],
                    "permanent": bool(permanent),
                    "extra_message_ids": job.get("extra_message_ids") or [],
                    "followup": job.get("followup"),
                }
            },
            upsert=True,
        )
        await self.deletion_col.delete_one({"_id": job["_id"]})
        return job["_id"]

    async def retry_dead_letter_deletion(self, job_id) -> bool:
        if self.deletion_dead_letter_col is None or self.deletion_col is None:
            return False
        try:
            parsed_id = ObjectId(job_id) if isinstance(job_id, str) else job_id
        except Exception:
            return False
        job = await self.deletion_dead_letter_col.find_one({"_id": parsed_id})
        if not job:
            return False
        await self.deletion_col.update_one(
            {"chat_id": job["chat_id"], "message_id": job["message_id"]},
            {
                "$set": {
                    "due_at": datetime.now(timezone.utc).timestamp(),
                    "attempts": 0,
                    "extra_message_ids": job.get("extra_message_ids") or [],
                    "followup": job.get("followup"),
                }
            },
            upsert=True,
        )
        await self.deletion_dead_letter_col.delete_one({"_id": parsed_id})
        return True
