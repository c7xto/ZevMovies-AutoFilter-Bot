import os
import time
import asyncio
import logging
import secrets
from dotenv import load_dotenv
from pyrogram.types import InlineKeyboardButton
from plugins.mobile_ui import MobileInlineKeyboardMarkup as InlineKeyboardMarkup
try:
    from pyrogram.types import LinkPreviewOptions
    def _no_preview(): return {"link_preview_options": LinkPreviewOptions(is_disabled=True)}
except ImportError:
    LinkPreviewOptions = None
    def _no_preview(): return {"disable_web_page_preview": True}
from pyrogram.enums import ParseMode
from database.db import db
from plugins.log_safety import redact_log_secrets
from verification import (
    VerificationResult,
    VerificationStatus,
    check_channel_membership,
)

load_dotenv()

logger = logging.getLogger(__name__)


def _html(text) -> str:
    """Escapes a string for safe use inside Telegram HTML-mode messages.
    Single shared definition — every plugin that builds HTML captions
    imports this instead of redefining it locally."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def report_internal_error(log, event: str, error: Exception, **context) -> str:
    """Log a redacted structured error and return a public correlation code."""
    reference = f"{event.upper().replace('_', '-')[:20]}-{secrets.token_hex(3).upper()}"
    safe_context = {
        key: redact_log_secrets(value) for key, value in context.items()
    }
    log.error(
        "event=%s reference=%s error_type=%s error=%s context=%s",
        event,
        reference,
        type(error).__name__,
        redact_log_secrets(error),
        safe_context,
    )
    return reference


def public_error_message(reference: str) -> str:
    return f"The operation could not be completed. Reference: {reference}"


def html_user_mention(user) -> str:
    user_id = int(getattr(user, "id", 0))
    name = _html(getattr(user, "first_name", None) or "User")
    return f'<a href="tg://user?id={user_id}">{name}</a>'


def callback_data(prefix: str, value, max_bytes: int = 64) -> str:
    """Build callback data without splitting UTF-8 or exceeding Telegram's limit."""
    prefix_bytes = prefix.encode("utf-8")
    if len(prefix_bytes) >= max_bytes:
        raise ValueError("Callback prefix leaves no room for a value")
    value_bytes = str(value).encode("utf-8")[:max_bytes - len(prefix_bytes)]
    return prefix + value_bytes.decode("utf-8", errors="ignore")

# Single shared source of truth for admin IDs — parsed as a comma-separated
# list so multi-admin setups (ADMIN_ID=123,456) work everywhere, not just
# in broadcast.py. Import this everywhere instead of re-parsing os.getenv.
ADMIN_ID = [int(x.strip()) for x in os.getenv("ADMIN_ID", "0").split(",") if x.strip()]

# Canonical help copy — single source both /help (admin.py) and the "ℹ️ Help"
# button (start.py) build from, so the two surfaces can't silently diverge
# again. English only — start.py's Malayalam translation is maintained
# separately since it's hand-translated, not derived from this.
HELP_STEPS_EN = [
    "Type a movie or series name",
    "Tap the file you want",
    "It's sent straight to your PM",
]
HELP_FOOTER_EN = "Can't find it? Use the <b>Request</b> button and we'll upload it within 24h."

