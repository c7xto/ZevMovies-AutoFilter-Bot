"""Durable broadcast jobs and their controls."""

import time
from bson.objectid import ObjectId


class BroadcastMixin:
    async def enqueue_broadcast(
        self,
        *,
        source_chat_id: int,
        source_message_id: int,
        admin_chat_id: int,
        status_message_id: int,
        created_by: int,
        due_at: float,
        target: str,
        do_pin: bool,
        do_delete: bool,
        total_users: int = 0,
        total_groups: int = 0,
    ):
        """Persist a scheduled broadcast without retaining Telegram objects."""
        if self.broadcast_col is None or target not in {"users", "groups", "both"}:
            return None
        active = await self.broadcast_col.count_documents(
            {"status": {"$in": ["pending", "running", "paused"]}}, limit=101
        )
        if active >= 100:
            return None
        now = time.time()
        document = {
            "source_chat_id": int(source_chat_id),
            "source_message_id": int(source_message_id),
            "admin_chat_id": int(admin_chat_id),
            "status_message_id": int(status_message_id),
            "created_by": int(created_by),
            "created_at": now,
            "due_at": max(now, float(due_at)),
            "target": target,
            "do_pin": bool(do_pin),
            "do_delete": bool(do_delete),
            "total_users": max(0, int(total_users)),
            "total_groups": max(0, int(total_groups)),
            "total_recipients": max(0, int(total_users)) + max(0, int(total_groups)),
            "status": "pending",
            "attempts": 0,
            "user_cursor": None,
            "group_cursor": None,
            "users_done": target == "groups",
            "groups_done": target == "users",
            "sent_users": 0,
            "failed_users": 0,
            "blocked_users": 0,
            "skipped_banned": 0,
            "sent_groups": 0,
            "failed_groups": 0,
        }
        result = await self.broadcast_col.insert_one(document)
        return result.inserted_id

    async def complete_broadcast(self, job_id, lock_token: str) -> bool:
        if self.broadcast_col is None:
            return False
        result = await self.broadcast_col.update_one(
            {"_id": job_id, "status": "running", "lock_token": lock_token},
            {
                "$set": {"status": "completed", "finished_at": time.time()},
                "$unset": {
                    "lock_token": "",
                    "locked_until": "",
                    "control_requested": "",
                },
            },
        )
        return result.matched_count == 1

    @staticmethod
    def _broadcast_job_id(job_id):
        try:
            return ObjectId(job_id) if isinstance(job_id, str) else job_id
        except Exception:
            return None

    async def get_broadcast(self, job_id):
        if self.broadcast_col is None:
            return None
        parsed_id = self._broadcast_job_id(job_id)
        if parsed_id is None:
            return None
        return await self.broadcast_col.find_one({"_id": parsed_id})

    async def list_recent_broadcasts(self, limit=8):
        if self.broadcast_col is None:
            return []
        cursor = (
            self.broadcast_col.find({})
            .sort("created_at", -1)
            .limit(max(1, min(int(limit), 20)))
        )
        return [document async for document in cursor]

    async def get_broadcast_control(self, job_id, lock_token: str):
        if self.broadcast_col is None:
            return None
        return await self.broadcast_col.find_one(
            {"_id": job_id, "status": "running", "lock_token": lock_token},
            {"status": 1, "control_requested": 1},
        )

    async def apply_broadcast_control(self, job_id, lock_token: str, action: str) -> bool:
        """Atomically release a running job after its current recipient."""
        if self.broadcast_col is None or action not in {"pause", "stop"}:
            return False
        now = time.time()
        terminal_status = "paused" if action == "pause" else "stopped"
        fields = {"status": terminal_status}
        fields["paused_at" if action == "pause" else "finished_at"] = now
        result = await self.broadcast_col.update_one(
            {
                "_id": job_id,
                "status": "running",
                "lock_token": lock_token,
                "control_requested": action,
            },
            {
                "$set": fields,
                "$unset": {"lock_token": "", "locked_until": "", "control_requested": ""},
            },
        )
        return result.matched_count == 1

    async def retry_broadcast(
        self, job_id, lock_token: str, error: Exception, delay_seconds: int, count_attempt: bool = True
    ) -> bool:
        if self.broadcast_col is None:
            return False
        result = await self.broadcast_col.update_one(
            {"_id": job_id, "status": "running", "lock_token": lock_token},
            {
                "$set": {
                    "status": "pending",
                    "due_at": time.time() + max(5, int(delay_seconds)),
                    "last_error_type": type(error).__name__,
                    "last_error": str(error)[:500],
                },
                "$inc": {"attempts": 1 if count_attempt else 0},
                # control_requested stays: a Stop tapped while waiting must count.
                "$unset": {"lock_token": "", "locked_until": ""},
            },
        )
        return result.matched_count == 1

    async def fail_broadcast(self, job_id, lock_token: str, error: Exception) -> bool:
        if self.broadcast_col is None:
            return False
        result = await self.broadcast_col.update_one(
            {"_id": job_id, "status": "running", "lock_token": lock_token},
            {
                "$set": {
                    "status": "failed",
                    "finished_at": time.time(),
                    "last_error_type": type(error).__name__,
                    "last_error": str(error)[:500],
                },
                "$unset": {"lock_token": "", "locked_until": "", "control_requested": ""},
            },
        )
        return result.matched_count == 1
