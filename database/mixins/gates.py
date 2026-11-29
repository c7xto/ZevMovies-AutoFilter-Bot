"""Access-gate verification state (two-stage and request-fsub)."""

import time
import logging
from datetime import datetime, timezone
from verification import VerificationResult, VerificationStatus
from database.limits import TWO_STAGE_VERIFY_INTERVAL

logger = logging.getLogger("database.db")


class GatesMixin:
    async def get_verification_cache(self, user_id: int, gate_keys: list[str]) -> dict:
        if self.verification_cache_col is None or not gate_keys:
            return {}
        documents = await self.verification_cache_col.find(
            {"user_id": int(user_id), "gate_key": {"$in": list(gate_keys)}}
        ).to_list(length=len(gate_keys))
        return {str(document.get("gate_key")): document for document in documents}

    async def mark_gate_verified(
        self,
        user_id: int,
        gate_key: str,
        interval_seconds: int,
        grace_seconds: int = 900,
    ):
        if self.verification_cache_col is None:
            return False
        now = datetime.now(timezone.utc)
        valid_until = datetime.fromtimestamp(now.timestamp() + max(60, int(interval_seconds)), timezone.utc)
        grace_until = datetime.fromtimestamp(valid_until.timestamp() + max(0, int(grace_seconds)), timezone.utc)
        await self.verification_cache_col.update_one(
            {"user_id": int(user_id), "gate_key": str(gate_key)},
            {
                "$set": {
                    "verified_at": now,
                    "valid_until": valid_until,
                    "grace_until": grace_until,
                }
            },
            upsert=True,
        )
        return {"valid_until": valid_until, "grace_until": grace_until}

    async def invalidate_gate_verification(self, user_id: int, gate_key: str):
        if self.verification_cache_col is None:
            return False
        await self.verification_cache_col.delete_one(
            {"user_id": int(user_id), "gate_key": str(gate_key)}
        )
        return True

    async def get_two_stage_gate_status(self, user_id: int) -> VerificationResult:
        """Return PASS when cached verification is valid, DENY when due."""
        if self.users_col is None:
            return VerificationResult.indeterminate("users_collection_unavailable")
        try:
            doc = await self.users_col.find_one({"_id": user_id}, {"two_stage_verified_at": 1})
            last = doc.get("two_stage_verified_at", 0) if doc else 0
            if (time.time() - last) >= TWO_STAGE_VERIFY_INTERVAL:
                return VerificationResult.deny("two_stage_due")
            return VerificationResult.allow("two_stage_cached")
        except Exception as exc:
            logger.warning(
                "verification_indeterminate gate=two_stage_due error_type=%s",
                type(exc).__name__,
            )
            return VerificationResult.indeterminate("two_stage_state_unavailable")

    async def check_two_stage_due(self, user_id: int) -> bool:
        """Compatibility wrapper; indeterminate state is treated as due."""
        result = await self.get_two_stage_gate_status(user_id)
        return result.status is not VerificationStatus.PASS

    async def mark_two_stage_verified(self, user_id: int):
        if self.users_col is None:
            logger.warning("two_stage_cache_write_failed reason=users_collection_unavailable")
            return False
        try:
            await self.users_col.update_one(
                {"_id": user_id}, {"$set": {"two_stage_verified_at": time.time()}}, upsert=True
            )
            return True
        except Exception as exc:
            logger.warning("two_stage_cache_write_failed error_type=%s", type(exc).__name__)
            return False

    async def get_req_fsub_interval(self):
        config = await self.get_config()
        return int(config.get("req_fsub_interval_hours", 24)) * 3600

    async def get_req_fsub_gate_status(self, user_id: int) -> VerificationResult:
        if self.users_col is None:
            return VerificationResult.indeterminate("users_collection_unavailable")
        try:
            doc = await self.users_col.find_one({"_id": user_id}, {"req_fsub_last": 1})
            last = doc.get("req_fsub_last", 0) if doc else 0
            interval = await self.get_req_fsub_interval()
            if (time.time() - last) >= interval:
                return VerificationResult.deny("request_fsub_due")
            return VerificationResult.allow("request_fsub_cached")
        except Exception as exc:
            logger.warning(
                "verification_indeterminate gate=request_fsub_due error_type=%s",
                type(exc).__name__,
            )
            return VerificationResult.indeterminate("request_fsub_state_unavailable")

    async def check_req_fsub_due(self, user_id: int) -> bool:
        """Compatibility wrapper; indeterminate state is treated as due."""
        result = await self.get_req_fsub_gate_status(user_id)
        return result.status is not VerificationStatus.PASS

    async def mark_req_fsub_verified(self, user_id: int):
        if self.users_col is None:
            return
        try:
            await self.users_col.update_one(
                {"_id": user_id}, {"$set": {"req_fsub_last": time.time()}}, upsert=True
            )
        except Exception:
            pass
