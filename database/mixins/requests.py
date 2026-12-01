"""Missed searches and pending user requests."""

import re
import time
from datetime import datetime, timezone

from database.search_text import _fuzzy_query_identity, normalize_file_name, primary_search_identity

# Most recent people remembered on one missed search, and told in one job.
MAX_MISSED_SEARCHERS = 50
MAX_MISSED_NOTICES_PER_JOB = 100


class RequestsMixin:
    async def log_missed_search(self, query: str, user_id=None):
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
        # Who to tell when the title arrives: only an id and a time, newest kept.
        if user_id and not any(s.get("id") == user_id for s in (existing or {}).get("searchers", [])):
            update["$push"] = {
                "searchers": {"$each": [{"id": user_id, "at": now}], "$slice": -MAX_MISSED_SEARCHERS}
            }
        try:
            await col.update_one({"_id": cleaned}, update, upsert=True)
        except Exception:
            pass
        return should_alert

    async def missed_searchers_for(self, file_name, limit=MAX_MISSED_NOTICES_PER_JOB):
        """Missed searches for this file's title that still have people to tell."""
        if self.main_db is None:
            return []
        title = primary_search_identity(file_name)
        # The _id has no punctuation; the first word only narrows the read.
        first = re.sub(r"[^a-z0-9]", "", title.split()[0]) if title else ""
        if not first:
            return []
        file_years = set(re.findall(r"\b(?:19|20)\d{2}\b", normalize_file_name(file_name)))
        cursor = self.main_db["missed_searches"].find(
            {"_id": {"$regex": re.escape(first)}, "searchers.0": {"$exists": True}}
        )
        found, left = [], max(1, int(limit))
        async for doc in cursor:
            wanted = doc.get("original") or doc["_id"]
            years = set(re.findall(r"\b(?:19|20)\d{2}\b", wanted))
            if _fuzzy_query_identity(wanted) != title or (years and file_years and not years & file_years):
                continue
            user_ids = list(dict.fromkeys(s["id"] for s in doc.get("searchers", []) if s.get("id")))[:left]
            if user_ids:
                found.append({"key": doc["_id"], "query": wanted, "user_ids": user_ids})
                left -= len(user_ids)
            if left <= 0:
                break
        return found

    async def forget_missed_searcher(self, query_id: str, user_id):
        if self.main_db is None:
            return
        await self.main_db["missed_searches"].update_one(
            {"_id": query_id}, {"$pull": {"searchers": {"id": user_id}}}
        )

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
