"""Config sync from the environment and config export."""

import os
import logging
from database.config_restore import redact_private_invites

logger = logging.getLogger("database.db")


class ConfigMixin:
    async def sync_config(self):
        if self.config_col is None:
            return
        config = await self.config_col.find_one({"_id": "bot_config"})
        migrations = {
            "log_channel": int(os.getenv("LOG_CHANNEL_ID", 0) or 0),
            "db_channel": int(os.getenv("DATABASE_CHANNEL_ID", 0) or 0),
            "update_channel_id": int(os.getenv("UPDATE_CHANNEL", 0) or 0),
            "update_channel": os.getenv("UPDATE_CHANNEL_LINK", ""),
            "main_group": os.getenv("MAIN_GROUP_LINK", ""),
            "request_channel_id": int(os.getenv("REQUEST_CHANNEL_ID", 0) or 0),
        }
        fields_to_set = {}
        for key, env_val in migrations.items():
            if config is None or key not in config:
                if env_val:
                    fields_to_set[key] = env_val
                    logger.info(
                        "  📥 Migrating '%s' from .env (value_type=%s; value redacted)",
                        key,
                        type(env_val).__name__,
                    )
        if fields_to_set:
            await self.config_col.update_one({"_id": "bot_config"}, {"$set": fields_to_set}, upsert=True)
            logger.info(f"✅ Config sync complete — {len(fields_to_set)} field(s) migrated.")
        else:
            logger.info("✅ Config sync complete — nothing to migrate.")

    async def export_config(self, *, include_private_invites=False):
        config = await self.get_config()
        exclude = {
            "_id",
            "log_channel",
            "request_channel_id",
            "admin_id",
            "db_channels",
            "update_channel_id",
            "db_channel",
        }
        safe = {k: v for k, v in config.items() if k not in exclude}
        if include_private_invites:
            return safe

        # Ordinary backups are shareable configuration artifacts, not secret
        # containers. Strip cached gate links and recursively redact any
        # private invite embedded in another configurable string.
        for channel_key in ("fsub_channels", "req_fsub_channels", "two_stage_channels"):
            if channel_key in safe:
                safe[channel_key] = [
                    ({"id": e.get("id")} if isinstance(e, dict) else e) for e in safe[channel_key]
                ]
        return redact_private_invites(safe)
