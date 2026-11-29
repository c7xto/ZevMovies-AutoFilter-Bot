"""Missed searches and pending user requests."""

import re
import time
from datetime import datetime, timezone


class RequestsMixin:
    async def log_missed_search(self, query: str):
        if self.main_db is None:
            return False
        col = self.main_db["missed_searches"]
        cleaned = re.sub(r"[^a-zA-Z0-9 ]", "", query.lower()).strip()
        if not cleaned:
            return False
        now = time.time()
        cooldown = 3600
        existing = await col.find_one({"_id": cleaned})
        should_alert = existing is None or (now - existing.get("last_alerted", 0)) > cooldown
        # last_searched_at (a real BSON date) drives the TTL index in
        # ensure_indexes() — last_searched (epoch float) is kept as-is for
        # any existing reader of that field; MongoDB TTL only acts on Date
        # fields, so the two coexist rather than replacing one with the other.
        update = {
            "$inc": {"count": 1},
            "$set": {"last_searched": now, "original": query, "last_searched_at": datetime.now(timezone.utc)},
        }
        if should_alert:
            update["$set"]["last_alerted"] = now
        try:
            await col.update_one({"_id": cleaned}, update, upsert=True)
        except Exception:
            pass
        return should_alert

    async def get_top_missed(self, limit=15):
        if self.main_db is None:
            return []
        cursor = self.main_db["missed_searches"].find({}).sort("count", -1).limit(limit)
        return [doc async for doc in cursor]

    async def clear_missed_search(self, query_id: str):
        if self.main_db is None:
            return
        await self.main_db["missed_searches"].delete_one({"_id": query_id})

    async def save_pending_request(self, user_id, movie_name):
        if self.main_db is None:
            return
        requests_col = self.main_db["pending_requests"]
        # requested_at (a real BSON date) drives the TTL index in
        # ensure_indexes() — timestamp (epoch float) is kept as-is for any
        # existing reader of that field, same coexistence approach as
        # log_missed_search()'s last_searched_at above.
        await requests_col.update_one(
            {"user_id": user_id, "movie_name": movie_name.lower().strip()},
            {
                "$set": {
                    "user_id": user_id,
                    "movie_name": movie_name.lower().strip(),
                    "original_name": movie_name,
                    "timestamp": time.time(),
                    "requested_at": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )

    async def delete_pending_request(self, user_id, movie_name):
        if self.main_db is None:
            return
        await self.main_db["pending_requests"].delete_one(
            {"user_id": user_id, "movie_name": movie_name.lower().strip()}
        )

    async def pending_request_exists(self, user_id, movie_name) -> bool:
        """Used by the manual "Mark Uploaded" admin ticket flow to check
        whether _fulfill_matching_requests() already auto-fulfilled (and
        deleted) this same request before the admin got to it — avoids a
        duplicate "your movie is ready" ping to the user."""
        if self.main_db is None:
            return False
        doc = await self.main_db["pending_requests"].find_one(
            {"user_id": user_id, "movie_name": movie_name.lower().strip()}
        )
        return doc is not None
