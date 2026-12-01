"""Rate limits and action leases."""

import logging
import secrets
from datetime import datetime, timezone
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

logger = logging.getLogger("database.db")


class OperationsMixin:
    async def consume_rate_limit(
        self, scope: str, key: str, limit: int, window_seconds: int
    ) -> tuple[bool, int]:
        """Atomically consume a continuously refilled MongoDB token bucket."""
        if self.rate_limits_col is None:
            logger.error("Rate-limit store unavailable; rejecting %s:%s", scope, key)
            return False, max(1, int(window_seconds))
        now = datetime.now(timezone.utc)
        refill_per_second = float(limit) / float(window_seconds)
        document_id = f"{scope}:{key}"
        elapsed_seconds = {
            "$divide": [
                {
                    "$max": [
                        0,
                        {"$subtract": [now, {"$ifNull": ["$updated_at", now]}]},
                    ]
                },
                1000,
            ]
        }
        available_tokens = {
            "$min": [
                float(limit),
                {
                    "$add": [
                        {"$ifNull": ["$tokens", float(limit)]},
                        {"$multiply": [elapsed_seconds, refill_per_second]},
                    ]
                },
            ]
        }
        try:
            document = await self.rate_limits_col.find_one_and_update(
                {"_id": document_id},
                [
                    {"$set": {"_available_tokens": available_tokens}},
                    {
                        "$set": {
                            "scope": scope,
                            "key": str(key),
                            "allowed": {"$gte": ["$_available_tokens", 1.0]},
                            "tokens": {
                                "$cond": [
                                    {"$gte": ["$_available_tokens", 1.0]},
                                    {"$subtract": ["$_available_tokens", 1.0]},
                                    "$_available_tokens",
                                ]
                            },
                            "updated_at": now,
                            "expires_at": datetime.fromtimestamp(
                                now.timestamp() + (window_seconds * 2), timezone.utc
                            ),
                        }
                    },
                    {"$unset": "_available_tokens"},
                ],
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
            allowed = bool(document and document.get("allowed"))
            remaining = float((document or {}).get("tokens", 0.0))
        except Exception as exc:
            logger.error(
                "Rate-limit store failure scope=%s error_type=%s",
                scope,
                type(exc).__name__,
            )
            allowed = False
            remaining = 0.0
        retry_after = max(1, int((max(0.0, 1.0 - remaining) / refill_per_second) + 0.999))
        return allowed, retry_after

    async def acquire_action_lease(self, scope: str, key: str, ttl_seconds: int) -> str | bool | None:
        """Acquire a distributed idempotency lease; None when it is taken and
        False when the store failed (the caller refuses in both cases)."""
        if self.action_leases_col is None:
            return None
        now = datetime.now(timezone.utc)
        document_id = f"{scope}:{key}"
        owner = secrets.token_urlsafe(18)
        try:
            await self.action_leases_col.delete_one({"_id": document_id, "expires_at": {"$lte": now}})
            await self.action_leases_col.insert_one(
                {
                    "_id": document_id,
                    "owner": owner,
                    "expires_at": datetime.fromtimestamp(now.timestamp() + ttl_seconds, timezone.utc),
                }
            )
            return owner
        except DuplicateKeyError:
            return None
        except Exception as exc:
            logger.error(
                "Action-lease store failure scope=%s error_type=%s",
                scope,
                type(exc).__name__,
            )
            return False

    async def release_action_lease(self, scope: str, key: str, owner: str):
        if self.action_leases_col is None:
            return
        try:
            await self.action_leases_col.delete_one({"_id": f"{scope}:{key}", "owner": owner})
        except Exception as exc:
            logger.warning(
                "Action-lease cleanup deferred scope=%s error_type=%s",
                scope,
                type(exc).__name__,
            )
