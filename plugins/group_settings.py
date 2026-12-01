"""Per-group options and the /settings panel for group admins."""

import logging
import re
import time

from pyrogram import Client, ContinuePropagation, StopPropagation, filters
from pyrogram.enums import ChatMemberStatus, ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import CallbackQuery, InlineKeyboardButton, Message

from database.db import db
from plugins.callbacks import answer_callback_safely
from plugins.mobile_ui import MobileInlineKeyboardMarkup as InlineKeyboardMarkup
from plugins.verification_channels import (
    ChannelConfigurationError,
    _is_private_invite,
    resolve_request_fsub_channel,
)
from utils import ADMIN_ID, _html

logger = logging.getLogger(__name__)

DELETE_CHOICES = (None, 120, 300, 600, 1800, 3600)
_OPTIONS_TTL = 60  # a busy chat must not cost a database read per message
_options_cache = {}
_PROMPT_TTL = 120
_awaiting_channel = {}  # group id -> (admin id, deadline): who was asked for the join channel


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
        # {"id", "title", "link", "join_request", "private"}: the group's own
        # join channel, required for files opened from this group's results.
        "gate_channel": settings.get("gate_channel"),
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


def forget_group_options(chat_id: int) -> None:
    _options_cache.pop(chat_id, None)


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


async def require_channel_admin(client, channel, user):
    """The bot must not hand out links to a channel the person does not run.
    One answer for "not found" and "not yours", so IDs cannot be probed."""
    if user is None:
        raise ChannelConfigurationError("Send it from your own account, not as an anonymous admin.")
    if user.id in ADMIN_ID:
        return
    try:
        chat = await client.get_chat(channel)
        member = await client.get_chat_member(chat.id, user.id)
        allowed = member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)
    except Exception:
        allowed = False
    if not allowed:
        raise ChannelConfigurationError("I could not find that channel, or you are not an admin there.")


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
    channel = options["gate_channel"]
    gate_rows = [("➕ Group join channel" + (f": {str(channel.get('title'))[:24]}" if channel else ""), "gate")]
    if channel and channel.get("private"):
        join_type = "Request to join" if channel.get("join_request") else "Direct join"
        gate_rows.append((f"🔐 Join type: {join_type}", "gate_mode"))
    if channel:
        gate_rows.append(("✕ Remove join channel", "gate_off"))
    rows = [
        ("🔎 Search: " + ("Only when mentioned" if options["quiet"] else "Every message"), "quiet"),
        (f"👋 Welcome message: {switch('welcome')}", "welcome"),
        (f"🧹 Delete join and leave notices: {switch('clean_service')}", "clean_service"),
        (f"🚫 Delete chat words (hi, ok): {switch('clean_chat')}", "clean_chat"),
        (f"⏱ Delete results after: {timer}", "auto_delete_time"),
        *gate_rows,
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


async def _note(message, text: str) -> None:
    note = await message.reply_text(text, parse_mode=ParseMode.HTML)
    await db.schedule_deletion(note.chat.id, note.id, _PROMPT_TTL)


@Client.on_callback_query(
    filters.regex(r"^gset:(quiet|welcome|clean_service|clean_chat|auto_delete_time|gate|gate_mode|gate_off|close)$")
)
async def group_settings_tap(client: Client, callback: CallbackQuery):
    chat = callback.message.chat
    if not await is_group_admin(client, chat.id, callback.from_user.id):
        return await answer_callback_safely(callback, "Only group admins can change this.", show_alert=True)
    await answer_callback_safely(callback)
    key = callback.data.split(":")[1]
    if key == "close":
        return await callback.message.delete()

    options = group_options(await db.get_group(chat.id))
    channel = options["gate_channel"]
    if key == "gate":
        _awaiting_channel[chat.id] = (callback.from_user.id, time.monotonic() + _PROMPT_TTL)
        return await _note(
            callback.message,
            "➕ <b>Group join channel</b>\n\n"
            "Reply to this message with the channel's @username or ID, or forward a post from it here "
            "(I only see forwards if I am an admin in this group).\n"
            "I must be an admin in that channel. /cancel to stop.",
        )
    if key == "gate_mode":
        if not (channel and channel.get("private")):
            return
        if not await is_group_admin(client, channel["id"], callback.from_user.id):
            return await _note(callback.message, "⚠️ Only an admin of that channel can change this.")
        request = not channel.get("join_request")
        try:
            link = await client.create_chat_invite_link(channel["id"], creates_join_request=request)
        except Exception as error:
            logger.warning("Group join link failed error_type=%s", type(error).__name__)
            return await _note(
                callback.message, "⚠️ I need the Invite Users right in that channel to change this."
            )
        value = {**channel, "join_request": request, "link": link.invite_link}
    elif key == "gate_off":
        value = None
    elif key == "auto_delete_time":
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
        fields["settings.gate_channel" if key.startswith("gate") else f"settings.{key}"] = value
    await db.update_group(chat.id, fields)
    _options_cache.pop(chat.id, None)

    text, markup = settings_view(chat.title, await get_group_options(chat.id), client.me.username)
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except MessageNotModified:
        pass


@Client.on_message(filters.group & ~filters.service, group=-1)  # before the group search reads it as a title
async def group_gate_input(client: Client, message: Message):
    """The answer to the "Group join channel" prompt: the channel is saved
    only when the bot is an administrator there."""
    chat_id = message.chat.id
    pending = _awaiting_channel.get(chat_id)
    if not pending:
        raise ContinuePropagation
    admin_id, deadline = pending
    anonymous_admin = bool(message.sender_chat and message.sender_chat.id == chat_id)
    if deadline < time.monotonic():
        _awaiting_channel.pop(chat_id, None)
        raise ContinuePropagation
    if not anonymous_admin and getattr(message.from_user, "id", None) != admin_id:
        raise ContinuePropagation
    if (message.text or "").startswith("/"):  # /cancel, or any other command, ends the prompt
        _awaiting_channel.pop(chat_id, None)
        raise ContinuePropagation

    from plugins.admin import channel_ref  # late: admin.py is the large admin plugin

    try:
        identifier, link = channel_ref(message)
        await require_channel_admin(client, identifier, message.from_user)
        verified = await resolve_request_fsub_channel(
            client, f"{identifier} {link}" if link else str(identifier)
        )
    except ChannelConfigurationError as error:
        await _note(message, f"⚠️ {_html(str(error))}\n\nSend the channel again, or /cancel.")
        raise StopPropagation
    options = group_options(await db.get_group(chat_id))
    await db.update_group(
        chat_id,
        {
            "settings.search_mode": "mention" if options["quiet"] else "all",
            "settings.gate_channel": {
                "id": verified.chat_id,
                "title": verified.title,
                "link": verified.link,
                "join_request": False,
                "private": _is_private_invite(verified.link),
            },
        },
    )
    _awaiting_channel.pop(chat_id, None)
    forget_group_options(chat_id)
    await _note(
        message,
        f"✅ Join channel set: <b>{_html(verified.title)}</b>\n"
        "Files opened from this group's results now need it. Open /settings to change or remove it.",
    )
    raise StopPropagation
