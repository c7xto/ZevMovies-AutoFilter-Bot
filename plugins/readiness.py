"""Bootstrap gate shared by all interactive Telegram handlers.

Kurigram must connect before its dispatcher exists, so a tiny connection-to-
ready window is unavoidable.  Database preparation is completed before that
connection, and these highest-priority handlers reject anything received in
the remaining window instead of allowing normal handlers to observe partially
initialized state.
"""

import asyncio
import logging

from pyrogram import Client, filters
from pyrogram.enums import ChatType
from pyrogram.types import CallbackQuery, ChatMemberUpdated, Message

from database.local_state import local_state
from plugins.callbacks import answer_callback_safely
from plugins.telegram_retry import INTERACTIVE_RETRY, telegram_call


logger = logging.getLogger(__name__)
_ready = asyncio.Event()


def mark_ready() -> None:
    _ready.set()


def mark_not_ready() -> None:
    _ready.clear()


def is_ready() -> bool:
    return _ready.is_set()


@Client.on_message(filters.all, group=-10_000)
async def readiness_message_gate(client: Client, message: Message):
    from plugins.live_library import capture_source_message

    if await capture_source_message(client, message):
        # Durable source receipt precedes readiness and 120-second dedupe.
        # Never send startup prompts or ordinary responses into the library.
        message.stop_propagation()
        return
    sender = getattr(message, "from_user", None)
    me = getattr(client, "me", None)
    if getattr(message, "outgoing", False) or (sender and me and sender.id == me.id):
        # Another session of this bot (an old deployment, a CLI) echoes our own
        # replies back as updates; answering them loops forever.
        message.stop_propagation()
        return
    if is_ready():
        claimed = await local_state.claim_once(
            "telegram-update-message", f"{message.chat.id}:{message.id}", 120
        )
        if claimed:
            return
        message.stop_propagation()
        return
    logger.info("Dropped update during bootstrap chat=%s", getattr(message.chat, "id", None))
    if getattr(message.chat, "type", None) != ChatType.PRIVATE:
        message.stop_propagation()  # never a public notice in groups or channels
        return
    await telegram_call(
        lambda: message.reply_text(
            "⏳ The bot is starting. Please try again in a few seconds.",
            reply_parameters=None,
        ),
        route="bootstrap_message",
        policy=INTERACTIVE_RETRY,
        retry_safe=False,
    )
    message.stop_propagation()


# Callbacks whose handler answers by itself. grppage# does, so its "Session
# expired" alerts can still show; the others answer with a toast as their
# first awaitable, before any database or Telegram I/O.
SELF_ANSWERING_CALLBACKS = (
    "grppage#", "page#", "rf#", "sendfile#", "sendall#", "vgate_check#",
    # Admin panel: every handler answers once, with its own toast; an
    # unanswered tap is caught by plugins/admin.py unanswered_admin_tap.
    "ad:", "admin_", "fm_", "gm_",
)


@Client.on_callback_query(group=-10_000)
async def readiness_callback_gate(client: Client, callback: CallbackQuery):
    # Telegram's callback deadline is stricter than any database operation:
    # ACK before even the duplicate-update lookup.
    data = str(getattr(callback, "data", "") or "")
    if not (is_ready() and data.startswith(SELF_ANSWERING_CALLBACKS)):
        await answer_callback_safely(callback)
    if is_ready():
        claimed = await local_state.claim_once(
            "telegram-update-callback", callback.id, 120
        )
        if claimed:
            return
        callback.stop_propagation()
        return
    await answer_callback_safely(
        callback,
        "The bot is still starting. Please retry shortly.",
        show_alert=True,
    )
    callback.stop_propagation()


@Client.on_chat_member_updated(group=-10_000)
async def readiness_member_gate(client: Client, update: ChatMemberUpdated):
    if is_ready():
        return
    update.stop_propagation()
