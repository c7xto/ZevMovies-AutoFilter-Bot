"""Per-group options and the /settings panel for group admins."""

import logging
import re
import time

from pyrogram import Client, filters
from pyrogram.enums import ChatMemberStatus, ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import CallbackQuery, InlineKeyboardButton, Message

from database.db import db
from plugins.callbacks import answer_callback_safely
from plugins.mobile_ui import MobileInlineKeyboardMarkup as InlineKeyboardMarkup
from utils import ADMIN_ID, _html

logger = logging.getLogger(__name__)

DELETE_CHOICES = (None, 120, 300, 600, 1800, 3600)
_OPTIONS_TTL = 60  # a busy chat must not cost a database read per message
_options_cache = {}


def group_options(group) -> dict:
    """A group's switches. New groups are quiet: the bot answers only when it
    is mentioned. Groups saved before this option keep searching everything."""
    settings = (group or {}).get("settings") or {}
    quiet = settings.get("search_mode", "all" if group else "mention") == "mention"
    return {
        "quiet": quiet,
        "welcome": settings.get("welcome", not quiet),
        "clean_service": settings.get("clean_service", not quiet),
        "clean_chat": settings.get("clean_chat", False),
        "auto_delete_time": settings.get("auto_delete_time"),
    }


async def get_group_options(chat_id: int) -> dict:
    cached = _options_cache.get(chat_id)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    options = group_options(await db.get_group(chat_id))
    if len(_options_cache) >= 2000:
        _options_cache.clear()
    _options_cache[chat_id] = (time.monotonic() + _OPTIONS_TTL, options)
    return options


def strip_mention(text: str, username: str):
    """``(mentioned, text without the bot's @username)``."""
    rest, count = re.subn(rf"@{re.escape(username)}(?!\w)", " ", text, flags=re.IGNORECASE)
    return bool(count), " ".join(rest.split()) if count else text.strip()


async def is_group_admin(client, chat_id: int, user_id: int) -> bool:
    if user_id in ADMIN_ID:
        return True
    try:
        member = await client.get_chat_member(chat_id, user_id)
    except Exception as error:
        logger.warning("Group admin check failed error_type=%s", type(error).__name__)
        return False
    return member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)


def settings_view(title: str, options: dict, username: str):
    def switch(key):
        return "On" if options[key] else "Off"

    seconds = options["auto_delete_time"]
    timer = f"{int(seconds) // 60} min" if seconds else "Default"
    text = (
        f"⚙️ <b>{_html(title)}</b>\n\n"
        + (
            f"I stay quiet here. Write <code>@{username} Leo 2023</code> to search."
            if options["quiet"]
            else "Every message here is searched as a title."
        )
        + "\n\nOnly group admins can change these."
    )
    rows = [
        ("🔎 Search: " + ("Only when mentioned" if options["quiet"] else "Every message"), "quiet"),
        (f"👋 Welcome message: {switch('welcome')}", "welcome"),
        (f"🧹 Delete join and leave notices: {switch('clean_service')}", "clean_service"),
        (f"🚫 Delete chat words (hi, ok): {switch('clean_chat')}", "clean_chat"),
        (f"⏱ Delete results after: {timer}", "auto_delete_time"),
        ("✕ Close", "close"),
    ]
    return text, InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=f"gset:{key}")] for label, key in rows]
    )


@Client.on_message(filters.group & filters.command("settings"))
async def group_settings_cmd(client: Client, message: Message):
    anonymous_admin = bool(message.sender_chat and message.sender_chat.id == message.chat.id)
    if not anonymous_admin and not (
        message.from_user and await is_group_admin(client, message.chat.id, message.from_user.id)
    ):
        return
    group = await db.get_group(message.chat.id)
    if not group:
        await db.add_group(message.chat.id, message.chat.title)
        group = await db.get_group(message.chat.id)
    text, markup = settings_view(message.chat.title, group_options(group), client.me.username)
    panel = await message.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    await db.schedule_deletion(panel.chat.id, panel.id, 600)


@Client.on_callback_query(filters.regex(r"^gset:(quiet|welcome|clean_service|clean_chat|auto_delete_time|close)$"))
async def group_settings_tap(client: Client, callback: CallbackQuery):
    chat = callback.message.chat
    if not await is_group_admin(client, chat.id, callback.from_user.id):
        return await answer_callback_safely(callback, "Only group admins can change this.", show_alert=True)
    await answer_callback_safely(callback)
    key = callback.data.split(":")[1]
    if key == "close":
        return await callback.message.delete()

    options = group_options(await db.get_group(chat.id))
    if key == "auto_delete_time":
        current = options[key]
        position = DELETE_CHOICES.index(current) if current in DELETE_CHOICES else -1
        value = DELETE_CHOICES[(position + 1) % len(DELETE_CHOICES)]
    else:
        value = not options[key]
    # The mode is always written too: a first save must not change how an old
    # or unknown group searches.
    quiet = value if key == "quiet" else options["quiet"]
    fields = {"settings.search_mode": "mention" if quiet else "all"}
    if key != "quiet":
        fields[f"settings.{key}"] = value
    await db.update_group(chat.id, fields)
    _options_cache.pop(chat.id, None)

    text, markup = settings_view(chat.title, await get_group_options(chat.id), client.me.username)
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except MessageNotModified:
        pass
