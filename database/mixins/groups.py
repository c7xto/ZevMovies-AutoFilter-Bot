"""Group records, bans, whitelist and search counters."""

import time


class GroupsMixin:
    async def add_group(self, group_id, group_title):
        if self.groups_col is None:
            return False
        group = await self.groups_col.find_one({"_id": group_id})
        if not group:
            await self.groups_col.insert_one(
                {
                    "_id": group_id,
                    "title": group_title,
                    "added": time.time(),
                    "whitelisted": False,
                    "banned": False,
                    "search_count": 0,
                    "settings": {"search_mode": "mention"},
                }
            )
            return True
        return False

    async def get_all_groups(self):
        if self.groups_col is None:
            return []
        cursor = self.groups_col.find({})
        return [doc async for doc in cursor]

    async def get_group_count(self):
        if self.groups_col is None:
            return 0
        return await self.groups_col.count_documents({})

    async def get_broadcast_group_count(self):
        """Return only groups that are eligible to receive broadcasts."""
        if self.groups_col is None:
            return 0
        return await self.groups_col.count_documents({"banned": {"$ne": True}})

    async def get_group(self, group_id):
        if self.groups_col is None:
            return None
        return await self.groups_col.find_one({"_id": group_id})

    async def update_group(self, group_id, fields: dict):
        if self.groups_col is None:
            return
        await self.groups_col.update_one({"_id": group_id}, {"$set": fields}, upsert=True)

    async def is_group_request_channel(self, channel_id) -> bool:
        """True when a group uses this chat as its request-to-join channel."""
        if self.groups_col is None:
            return False
        return bool(
            await self.groups_col.find_one(
                {"settings.gate_channel.id": channel_id, "settings.gate_channel.join_request": True},
                {"_id": 1},
            )
        )

    async def ban_group(self, group_id):
        if self.groups_col is None:
            return
        await self.groups_col.update_one({"_id": group_id}, {"$set": {"banned": True}}, upsert=True)

    async def unban_group(self, group_id):
        if self.groups_col is None:
            return
        await self.groups_col.update_one({"_id": group_id}, {"$set": {"banned": False}})

    async def is_group_banned(self, group_id):
        if self.groups_col is None:
            return False
        doc = await self.groups_col.find_one({"_id": group_id})
        return doc.get("banned", False) if doc else False

    async def is_group_whitelisted(self, group_id):
        if self.groups_col is None:
            return True
        doc = await self.groups_col.find_one({"_id": group_id})
        return doc.get("whitelisted", False) if doc else False

    async def increment_group_search(self, group_id):
        if self.groups_col is None:
            return
        await self.groups_col.update_one(
            {"_id": group_id},
            {"$inc": {"search_count": 1}, "$setOnInsert": {"settings": {"search_mode": "mention"}}},
            upsert=True,
        )

    async def get_top_groups(self, limit=10):
        if self.groups_col is None:
            return []
        cursor = self.groups_col.find({}).sort("search_count", -1).limit(limit)
        return [doc async for doc in cursor]
