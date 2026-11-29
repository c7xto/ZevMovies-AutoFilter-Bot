"""Building blocks shared by every /admin screen.

One ``nav`` helper edits the panel in place, swallows MessageNotModified and
answers the tap exactly once. Back buttons are blue, Next buttons green, every
other button plain.
"""

import logging

from pyrogram.enums import ButtonStyle
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    ChatAdministratorRights,
    InlineKeyboardButton,
    KeyboardButton,
    KeyboardButtonRequestChat,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from database.local_state import local_state
from plugins.callbacks import answer_callback_safely
from plugins.mobile_ui import MobileInlineKeyboardMarkup as Markup
from plugins.state import clear_state, get_state_context, set_state
from utils import _no_preview


logger = logging.getLogger(__name__)

# Callback names of the new panel. Everything starts with "ad:" so the
# readiness gate leaves the answer (and its toast) to these handlers.
ROOT = "ad:root"
CHANNELS = "ad:ch"
GATES = "ad:gt"
LIBRARY = "ad:lib"
LOOK = "ad:look"
GROUPS = "ad:grp"
SYSTEM = "ad:sys"

TITLES = {
    ROOT: "Control Center",
    CHANNELS: "Channels",
    GATES: "Access Gates",
    LIBRARY: "Library",
    LOOK: "Look & Text",
    GROUPS: "Groups & Broadcast",
    SYSTEM: "Status & Backup",
}

MAX_CALLBACK_BYTES = 64
_PICKER_NS = "admin-picker"
_PICKER_TTL = 600


def btn(text, data):
    if len(str(data).encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise ValueError("callback_data exceeds Telegram's 64-byte limit")
    return InlineKeyboardButton(text, callback_data=data)


def back_btn(target, label=None):
    """Blue Back button that always names the screen it returns to."""
    return InlineKeyboardButton(
        f"◀ {label or TITLES.get(target, 'Back')}",
        callback_data=target,
        style=ButtonStyle.PRIMARY,
    )


def next_btn(text, data):
    return InlineKeyboardButton(text, callback_data=data, style=ButtonStyle.SUCCESS)


def screen(rows, back=None, back_label=None):
    """Keyboard of ``rows`` plus one Back row to the parent screen."""
    rows = [list(row) for row in rows if row]
    if back:
        rows.append([back_btn(back, back_label)])
    return Markup(rows)


async def nav(callback, text, markup=None, *, toast=None, alert=False, parse_mode=None):
    """Answer the tap once, then show ``text`` in the same message."""
    await answer_callback_safely(callback, toast, show_alert=alert)
    kwargs = {"reply_markup": markup, **_no_preview()}
    if parse_mode is not None:
        kwargs["parse_mode"] = parse_mode
    try:
        await callback.message.edit_text(text[:4096], **kwargs)
    except MessageNotModified:
        return  # a double tap or a refresh with nothing new
    except Exception as exc:
        # A media message cannot become a text panel: send one fresh panel.
        logger.info("Admin panel edit failed, sending a new panel: %s", type(exc).__name__)
        await callback.message.reply_text(text[:4096], reply_parameters=None, **kwargs)


async def open_prompt(callback, state, text, markup, *, parse_mode=None):
    """Turn the panel into an input prompt; ``markup`` holds its Cancel."""
    message = callback.message
    await set_state(
        callback.from_user.id,
        state,
        prompt_chat_id=message.chat.id,
        prompt_message_id=message.id,
        return_text=message.text or message.caption or "",
        return_markup=message.reply_markup,
        return_entities=getattr(message, "entities", None),
    )
    await nav(callback, text, markup, parse_mode=parse_mode)


async def edit_prompt(client, admin_id, text, markup, *, parse_mode=None, keep=False, fallback=None):
    """Show ``text`` in the open prompt's message; close the prompt unless ``keep``."""
    context = await get_state_context(admin_id) or {}
    if keep and context.get("state"):
        await set_state(admin_id, context["state"])  # restart its timeout
    else:
        await clear_state(admin_id)
    kwargs = {"reply_markup": markup}
    if parse_mode is not None:
        kwargs["parse_mode"] = parse_mode
    chat_id, message_id = context.get("prompt_chat_id"), context.get("prompt_message_id")
    if chat_id and message_id:
        try:
            await client.edit_message_text(chat_id, message_id, text[:4096], **kwargs)
            return True
        except MessageNotModified:
            return True
        except Exception as exc:
            logger.info("Could not update admin prompt: %s", type(exc).__name__)
    if fallback is not None:
        await fallback.reply_text(text[:4096], reply_parameters=None, **kwargs)
    return False


async def remove_input(message):
    try:
        await message.delete()
    except Exception:
        pass


# ── Channel picker (Telegram request_chat reply keyboard) ─────────────────────


def picker_keyboard(button_id: int, *, post_messages=False, invite_users=False):
    rights = ChatAdministratorRights(
        can_post_messages=post_messages,
        can_invite_users=invite_users,
    )
    return ReplyKeyboardMarkup(
        [
            [
                KeyboardButton(
                    "📢 Pick a channel",
                    request_chat=KeyboardButtonRequestChat(
                        button_id=button_id,
                        chat_is_channel=True,
                        user_administrator_rights=rights,
                        bot_administrator_rights=rights,
                        request_title=True,
                        request_username=True,
                    ),
                )
            ]
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
        placeholder="Or paste @username / t.me link",
    )


async def send_picker(client, chat_id, admin_id, button_id, **rights):
    await drop_picker(client, admin_id)
    try:
        sent = await client.send_message(
            chat_id,
            "Tap 📢 Pick a channel below, or paste / forward instead.",
            reply_markup=picker_keyboard(button_id, **rights),
        )
    except Exception as exc:
        logger.info("Could not show channel picker: %s", type(exc).__name__)
        return None
    await local_state.set_json(
        _PICKER_NS, admin_id, {"chat_id": chat_id, "message_id": sent.id}, _PICKER_TTL
    )
    return sent


async def drop_picker(client, admin_id):
    """Remove the picker message and its reply keyboard, if one is open."""
    data = await local_state.get_json(_PICKER_NS, admin_id)
    if not data:
        return False
    await local_state.delete(_PICKER_NS, admin_id)
    try:
        await client.delete_messages(data["chat_id"], data["message_id"])
        return True
    except Exception:
        pass
    try:
        cleaner = await client.send_message(
            data["chat_id"], "✓", reply_markup=ReplyKeyboardRemove()
        )
        await cleaner.delete()
    except Exception:
        pass
    return True
