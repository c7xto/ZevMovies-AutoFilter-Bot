"""User records, bans and language preference."""

import logging
import time

logger = logging.getLogger(__name__)


class UsersMixin:
    async def save_user(self, user_id, first_name):
        if self.users_col is None:
            return False
        try:
            user = await self.users_col.find_one({"_id": user_id})
            if not user:
                await self.users_col.insert_one(
                    {"_id": user_id, "first_name": first_name, "joined": time.time()}
                )
                return True
            return False
        except Exception as error:
            logger.warning("User not saved: %s", type(error).__name__)
            return False

    async def mark_bot_user(self, user_id, bot_id):
        """Record that this user started ``bot_id`` (after a bot switch, the old
        bot's reminders stop for users the new bot has recorded)."""
        if self.users_col is None or not bot_id:
            return
        try:
            await self.users_col.update_one({"_id": user_id}, {"$addToSet": {"bots": str(bot_id)}})
        except Exception as error:
            logger.warning("Bot user not recorded: %s", type(error).__name__)

    async def get_all_users(self):
        if self.users_col is None:
            return []
        cursor = self.users_col.find({})
        return [doc["_id"] async for doc in cursor]

    async def get_user_count(self):
        """Return a count without materialising the complete user collection."""
        if self.users_col is None:
            return 0
        return await self.users_col.count_documents({})

    async def iter_user_ids(self, batch_size=500):
        """Stream recipient IDs for broadcasts instead of loading all users."""
        if self.users_col is None:
            return
        cursor = self.users_col.find({}, {"_id": 1}).batch_size(batch_size)
        async for doc in cursor:
            yield doc["_id"]

    async def iter_user_ids_after(self, after_id=None, batch_size=500):
        """Stream broadcast recipients after a durable numeric checkpoint."""
        if self.users_col is None:
            return
        query = {"_id": {"$gt": after_id}} if after_id is not None else {}
        cursor = (
            self.users_col.find(query, {"_id": 1})
            .sort("_id", 1)
            .batch_size(max(1, min(int(batch_size), 1000)))
        )
        async for doc in cursor:
            yield doc["_id"]

    async def delete_user(self, user_id):
        if self.users_col is None:
            return
        await self.users_col.delete_one({"_id": user_id})

    async def ban_user(self, user_id):
        if self.banned_col is None:
            return
        await self.banned_col.update_one({"_id": user_id}, {"$set": {"_id": user_id}}, upsert=True)

    async def unban_user(self, user_id):
        if self.banned_col is None:
            return
        await self.banned_col.delete_one({"_id": user_id})

    async def is_banned(self, user_id):
        if self.banned_col is None:
            return False
        doc = await self.banned_col.find_one({"_id": user_id})
        return doc is not None

    async def get_banned_users(self):
        if self.banned_col is None:
            return []
        cursor = self.banned_col.find({})
        return [doc["_id"] async for doc in cursor]

    async def get_user_language(self, user_id: int) -> str:
        """Persisted UI language preference — additive field on the existing
        users doc, same pattern as the old data_saver flag. Defaults to
        "en"; plugins/start.py's LANG_STRINGS defines what's translated."""
        if self.users_col is None:
            return "en"
        try:
            doc = await self.users_col.find_one({"_id": user_id}, {"language": 1})
            return doc.get("language", "en") if doc else "en"
        except Exception:
            return "en"

    async def set_user_language(self, user_id: int, lang: str):
        if self.users_col is None:
            return
        try:
            await self.users_col.update_one({"_id": user_id}, {"$set": {"language": lang}}, upsert=True)
        except Exception as error:
            logger.warning("Language not saved: %s", type(error).__name__)
