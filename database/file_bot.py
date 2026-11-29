"""Which bot a stored file_id belongs to.

Telegram file_ids only work for the bot that received them. Rows record that
bot's numeric id in ``file_bot``. Rows saved before that field existed belong
to the old bot while a switch is under way (``OLD_BOT_TOKEN`` is set), else
to the current bot. Only the numeric part before ':' of a token is read.
"""

import os


def _bot_id(env_name: str):
    head = (os.getenv(env_name) or "").split(":", 1)[0].strip()
    return head if head.isdigit() else None


def current_file_bot():
    """Numeric id of the running bot (from BOT_TOKEN), or None."""
    return _bot_id("BOT_TOKEN")


def legacy_file_bot():
    """Owner of rows without ``file_bot``."""
    return _bot_id("OLD_BOT_TOKEN") or current_file_bot()


def file_owner(document: dict):
    return str(document.get("file_bot") or "") or legacy_file_bot()


def is_stale_file(document: dict) -> bool:
    """True when the row's file_id was saved by another bot (unusable here)."""
    current = current_file_bot()
    owner = file_owner(document)
    return bool(current and owner and owner != current)
