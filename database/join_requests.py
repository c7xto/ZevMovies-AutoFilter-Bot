"""Pending channel join requests and the file each user is waiting for.

Both collections live in the operations database (db.operations_db):

  join_requests  _id "<user_id>:<channel>", user_id, channel (channel_key),
                 requested_at. No expiry: Telegram keeps a request pending
                 until it is handled, and it sends no new update while it is,
                 so an expired record would lock the user out. A pending
                 request counts as a passed request-mode gate; the bot never
                 approves it.
  waiting_files  _id user_id, file_obj_id, chat_id, prompt_chat_id,
                 prompt_message_id, state "waiting"|"sent", created_at,
                 expires_at (TTL, 1 day). One per user, the latest press wins.
                 claim_waiting() flips waiting -> sent in one atomic update, so
                 a duplicate update or a parallel "Try again" sends it once.

Indexes are created lazily on first use (once per process and database).
"""

import asyncio
from datetime import datetime, timedelta, timezone

from pymongo import ReturnDocument

from database.db import db

WAITING_FILE_TTL = timedelta(days=1)


class JoinRequestStore:
    def __init__(self, database=None):
        self._database = database
        self._indexed_for = None
        self._index_lock = asyncio.Lock()

    def _db(self):
        if self._database is not None:
            return self._database
        return getattr(db, "operations_db", None)

    async def _collections(self):
        database = self._db()
        if database is None:
            return None, None
        requests, waiting = database["join_requests"], database["waiting_files"]
        if self._indexed_for is not database:
            async with self._index_lock:
                if self._indexed_for is not database:
                    await requests.create_index("user_id", name="join_request_user")
                    await waiting.create_index(
                        "expires_at", expireAfterSeconds=0, name="waiting_file_ttl"
                    )
                    self._indexed_for = database
        return requests, waiting

    async def record_request(self, user_id: int, channel: str) -> bool:
        requests, _ = await self._collections()
        if requests is None:
            return False
        now = datetime.now(timezone.utc)
        await requests.update_one(
            {"_id": f"{int(user_id)}:{channel}"},
            {
                "$set": {
                    "user_id": int(user_id),
                    "channel": channel,
                    "requested_at": now,
                },
                # Older records carried a TTL date; drop it so they never expire.
                "$unset": {"expires_at": ""},
            },
            upsert=True,
        )
        return True

    async def pending_channels(self, user_id: int, channels) -> set[str]:
        requests, _ = await self._collections()
        channels = [c for c in channels if c]
        if requests is None or not channels:
            return set()
        documents = await requests.find(
            {"user_id": int(user_id), "channel": {"$in": channels}}
        ).to_list(length=len(channels))
        return {str(document.get("channel")) for document in documents}

    async def save_waiting(
        self, user_id: int, file_obj_id: str, chat_id: int, prompt_chat_id: int, prompt_message_id: int
    ) -> bool:
        _, waiting = await self._collections()
        if waiting is None:
            return False
        now = datetime.now(timezone.utc)
        await waiting.replace_one(
            {"_id": int(user_id)},
            {
                "file_obj_id": str(file_obj_id),
                "chat_id": int(chat_id),
                "prompt_chat_id": int(prompt_chat_id),
                "prompt_message_id": int(prompt_message_id),
                "state": "waiting",
                "created_at": now,
                "expires_at": now + WAITING_FILE_TTL,
            },
            upsert=True,
        )
        return True

    async def get_waiting(self, user_id: int) -> dict | None:
        _, waiting = await self._collections()
        if waiting is None:
            return None
        return await waiting.find_one(
            {"_id": int(user_id), "state": "waiting", "expires_at": {"$gt": datetime.now(timezone.utc)}}
        )

    async def claim_waiting(self, user_id: int, file_obj_id: str, prompt_message_id: int) -> dict | None:
        """Atomically mark this exact waiting file as sent; None if not ours to send."""
        _, waiting = await self._collections()
        if waiting is None:
            return None
        return await waiting.find_one_and_update(
            {
                "_id": int(user_id),
                "state": "waiting",
                "file_obj_id": str(file_obj_id),
                "prompt_message_id": int(prompt_message_id),
            },
            {"$set": {"state": "sent", "sent_at": datetime.now(timezone.utc)}},
            return_document=ReturnDocument.AFTER,
        )

    async def was_sent(self, user_id: int, file_obj_id: str, prompt_message_id: int) -> bool:
        _, waiting = await self._collections()
        if waiting is None:
            return False
        document = await waiting.find_one(
            {
                "_id": int(user_id),
                "state": "sent",
                "file_obj_id": str(file_obj_id),
                "prompt_message_id": int(prompt_message_id),
            }
        )
        return document is not None


join_requests = JoinRequestStore()
