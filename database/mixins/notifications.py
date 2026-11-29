"""Notification outbox: announcements and request fulfilment."""

import time
import logging
import hashlib
from datetime import datetime, timezone
from pymongo import ReturnDocument
from database.limits import MAX_NOTIFICATION_OUTBOX_JOBS
from database.search_text import normalized_search_identity, primary_search_identity

logger = logging.getLogger("database.db")


class NotificationsMixin:
    async def enqueue_notification_job(self, kind: str, coalesce_key: str, payload: dict, delay_seconds=0):
        """Persist a coalesced, bounded notification-pipeline job."""
        if self.announcement_col is None:
            raise RuntimeError("Announcement outbox is unavailable")
        now = time.time()
        digest = hashlib.sha256(coalesce_key.encode("utf-8")).hexdigest()[:32]
        job_id = f"{kind}:{digest}"
        existing = await self.announcement_col.find_one({"_id": job_id}, {"_id": 1})
        if existing is None:
            depth = await self.announcement_col.count_documents({}, limit=MAX_NOTIFICATION_OUTBOX_JOBS)
            if depth >= MAX_NOTIFICATION_OUTBOX_JOBS:
                logger.warning(
                    "notification_outbox_full kind=%s policy=drop_new depth=%s",
                    kind,
                    depth,
                )
                return None
        due_at = now + max(0.0, float(delay_seconds))
        await self.announcement_col.update_one(
            {"_id": job_id},
            {
                "$set": {
                    "kind": kind,
                    "payload": dict(payload),
                    "expires_at": datetime.fromtimestamp(now + (7 * 24 * 3600), timezone.utc),
                },
                "$setOnInsert": {"created_at": now, "attempts": 0},
                "$inc": {"revision": 1},
                "$min": {"due_at": due_at},
            },
            upsert=True,
        )
        return job_id

    async def enqueue_announcement(self, file_name: str, delay_seconds=0):
        title_key = primary_search_identity(file_name) or normalized_search_identity(file_name)
        return await self.enqueue_notification_job(
            "announcement",
            title_key,
            {"file_name": str(file_name)},
            delay_seconds,
        )

    async def enqueue_request_fulfillment(self, file_name: str, delay_seconds=0):
        title_key = primary_search_identity(file_name) or normalized_search_identity(file_name)
        return await self.enqueue_notification_job(
            "request_fulfillment",
            title_key,
            {"file_name": str(file_name)},
            delay_seconds,
        )

    async def claim_due_notification(self, lease_seconds=300, kind=None):
        if self.announcement_col is None:
            return None
        now = time.time()
        return await self.announcement_col.find_one_and_update(
            {
                **({"kind": kind} if kind else {}),
                "due_at": {"$lte": now},
                "$or": [
                    {"locked_until": {"$exists": False}},
                    {"locked_until": {"$lte": now}},
                ],
            },
            {
                "$set": {"locked_until": now + lease_seconds},
                "$inc": {"attempts": 1},
            },
            sort=[("due_at", 1)],
            return_document=ReturnDocument.AFTER,
        )

    async def claim_due_announcement(self, lease_seconds=300):
        return await self.claim_due_notification(lease_seconds)

    async def complete_announcement(self, job_id, revision=None):
        if self.announcement_col is not None:
            query = {"_id": job_id}
            if revision is not None:
                query["revision"] = revision
            result = await self.announcement_col.delete_one(query)
            if revision is not None and result.deleted_count == 0:
                await self.announcement_col.update_one(
                    {"_id": job_id},
                    {
                        "$min": {"due_at": time.time()},
                        "$unset": {"locked_until": ""},
                    },
                )

    async def retry_announcement(self, job_id, delay_seconds, revision=None):
        if self.announcement_col is not None:
            query = {"_id": job_id}
            if revision is not None:
                query["revision"] = revision
            result = await self.announcement_col.update_one(
                query,
                {
                    "$set": {
                        "due_at": time.time() + max(1.0, float(delay_seconds)),
                    },
                    "$unset": {"locked_until": ""},
                },
            )
            if revision is not None and result.matched_count == 0:
                await self.announcement_col.update_one(
                    {"_id": job_id},
                    {
                        "$min": {"due_at": time.time()},
                        "$unset": {"locked_until": ""},
                    },
                )

    async def notification_outbox_depth(self):
        if self.announcement_col is None:
            return 0
        return await self.announcement_col.count_documents({}, limit=MAX_NOTIFICATION_OUTBOX_JOBS + 1)
