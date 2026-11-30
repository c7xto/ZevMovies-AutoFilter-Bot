import logging
from dotenv import load_dotenv
from pyrogram import Client, filters, ContinuePropagation, StopPropagation
from pyrogram.errors import MessageNotModified
from pyrogram.types import Message, InlineKeyboardButton, CallbackQuery
from plugins.mobile_ui import MobileInlineKeyboardMarkup as InlineKeyboardMarkup
from pyrogram.enums import ParseMode
from database.db import db
from plugins.state import get_state
from plugins.callbacks import answer_callback_safely
from plugins.admin_ui import GROUPS, back_btn, screen
from plugins.group_settings import forget_group_options
from plugins.ui_helpers import begin_prompt, delete_prompt_input, finish_prompt, restore_prompt
from utils import ADMIN_ID, _html

load_dotenv()

logger = logging.getLogger(__name__)

_BACK_BTN = screen([], back=GROUPS)
_LIST = "gm_settings_prompt"


def _status_icon(group):
    return "🚫" if group.get("banned") else ("✅" if group.get("whitelisted") else "⚪")


def _group_buttons(groups):
    return [
        [
            InlineKeyboardButton(
                f"{_status_icon(g)} {str(g.get('title') or 'Unknown')[:22]}",
                callback_data=f"gm_view_settings#{g['_id']}",
            )
        ]
        for g in groups
    ]


async def _edit(callback, text, markup, parse_mode=None):
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=parse_mode)
    except MessageNotModified:
        pass


# ── MANAGE GROUPS (list) ──────────────────────────────────────────────────────


@Client.on_callback_query(filters.regex(r"^gm_settings_prompt$") & filters.user(ADMIN_ID))
async def gm_settings_prompt(client: Client, callback: CallbackQuery):
    """Shows connected groups as buttons — no text input needed."""
    await answer_callback_safely(callback)
    groups = await db.get_all_groups()
    if not groups:
        await _edit(callback, "⚙️ No groups connected yet.", _BACK_BTN)
        return

    buttons = _group_buttons(groups[:20])
    if len(groups) > 20:
        buttons.append(
            [InlineKeyboardButton(f"…and {len(groups) - 20} more (use Find group)", callback_data="gm_find")]
        )
    buttons.append([back_btn(GROUPS)])
    await _edit(
        callback,
        f"⚙️ **Manage groups**\n\nTotal: `{len(groups)}` groups. Tap one to configure it.\n"
        "✅ whitelisted · 🚫 banned · ⚪ normal",
        InlineKeyboardMarkup(buttons),
    )


# ── PER-GROUP SETTINGS ────────────────────────────────────────────────────────


async def _settings_view(group_id):
    group = await db.get_group(group_id)
    if not group:
        return None
    settings = group.get("settings", {})
    auto_del = settings.get("auto_delete_time")
    auto_del_label = f"{max(1, int(auto_del) // 60)} min override" if auto_del else "Global default"
    whitelisted = group.get("whitelisted", False)
    banned = group.get("banned", False)
    channel = settings.get("gate_channel")
    channel_label = f"{channel.get('title')} ({channel.get('id')})" if channel else "None"
    text = (
        f"⚙️ **Settings for:** {group.get('title', 'Unknown')}\n"
        f"🆔 `{group_id}`\n\n"
        f"🚫 Banned: `{banned}`\n"
        f"✅ Whitelisted: `{whitelisted}`\n"
        f"⏱ Auto-delete: `{auto_del_label}`\n"
        f"📢 Join channel: `{channel_label}`\n"
        f"🔍 Total searches: `{group.get('search_count', 0)}`"
    )
    access_button = (
        InlineKeyboardButton("✅ Unban", callback_data=f"gm_unban_confirm#{group_id}")
        if banned
        else InlineKeyboardButton("🚫 Ban", callback_data=f"gm_ban_confirm#{group_id}")
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "⚪ Remove Whitelist" if whitelisted else "✅ Whitelist",
                    callback_data=f"gm_whitelist#{group_id}",
                ),
                access_button,
            ],
            [InlineKeyboardButton("⏱ Auto-Delete Override", callback_data=f"gm_set_autodel#{group_id}")],
            *(
                [[InlineKeyboardButton("✕ Clear join channel", callback_data=f"gm_gate_clear#{group_id}")]]
                if channel
                else []
            ),
            [back_btn(_LIST, "Manage groups")],
        ]
    )
    return text, markup


def _group_id(callback):
    try:
        return int(callback.data.split("#")[1])
    except (ValueError, IndexError):
        return None


_NOT_FOUND = "⚠️ Group not found in the database."


async def _show_settings(callback, group_id, note=""):
    view = await _settings_view(group_id) if group_id is not None else None
    if view is None:
        await _edit(callback, _NOT_FOUND, screen([], back=_LIST, back_label="Manage groups"))
        return
    text, markup = view
    await _edit(callback, (note + "\n\n" if note else "") + text, markup)


@Client.on_callback_query(filters.regex(r"^gm_view_settings#") & filters.user(ADMIN_ID))
async def gm_view_settings(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback)
    await _show_settings(callback, _group_id(callback))


@Client.on_callback_query(filters.regex(r"^gm_whitelist#") & filters.user(ADMIN_ID))
async def gm_whitelist_toggle(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "Updating group access…")
    group_id = _group_id(callback)
    group = await db.get_group(group_id) if group_id is not None else None
    if not group:
        return await _show_settings(callback, None)
    new_val = not group.get("whitelisted", False)
    await db.update_group(group_id, {"whitelisted": new_val})
    await _show_settings(callback, group_id, "✅ Whitelisted" if new_val else "✅ Whitelist removed")


@Client.on_callback_query(filters.regex(r"^gm_ban_confirm#") & filters.user(ADMIN_ID))
async def gm_ban_confirm(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "Banning group…")
    group_id = _group_id(callback)
    if group_id is not None:
        await _ban_group(client, group_id)
    await _show_settings(callback, group_id, "✅ Group banned; the bot left it and will not rejoin.")


@Client.on_callback_query(filters.regex(r"^gm_unban_confirm#") & filters.user(ADMIN_ID))
async def gm_unban_confirm(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "Unbanning group…")
    group_id = _group_id(callback)
    if group_id is not None:
        await db.unban_group(group_id)
    await _show_settings(callback, group_id, "✅ Group unbanned")


@Client.on_callback_query(filters.regex(r"^gm_gate_clear#") & filters.user(ADMIN_ID))
async def gm_gate_clear(client: Client, callback: CallbackQuery):
    group_id = _group_id(callback)
    if group_id is None:
        return await answer_callback_safely(callback, "❌ Malformed callback.", show_alert=True)
    await answer_callback_safely(callback)
    await db.update_group(group_id, {"settings.gate_channel": None})
    forget_group_options(group_id)
    await _show_settings(callback, group_id, "✅ Join channel cleared")


@Client.on_callback_query(filters.regex(r"^gm_set_autodel#") & filters.user(ADMIN_ID))
async def gm_set_autodel_prompt(client: Client, callback: CallbackQuery):
    group_id = _group_id(callback)
    if group_id is None:
        return await answer_callback_safely(callback, "❌ Malformed callback.", show_alert=True)
    await begin_prompt(
        callback,
        f"gm_autodel#{group_id}",
        f"⏱ **Auto-Delete Override for group `{group_id}`**\n\n"
        f"Send the number of minutes (1–60).\n"
        f"Send `0` to use the global default.",
    )


# ── FIND GROUP ────────────────────────────────────────────────────────────────


@Client.on_callback_query(filters.regex(r"^gm_find$") & filters.user(ADMIN_ID))
async def gm_find_prompt(client: Client, callback: CallbackQuery):
    await begin_prompt(
        callback, "gm_find", "🔍 **Find Group**\n\nSend a **Group ID** or part of a **group name**."
    )


# ── SHARED BAN HELPER ─────────────────────────────────────────────────────────


async def _ban_group(client, group_id: int):
    """Bans a group: marks in DB, sends farewell, leaves."""
    await db.ban_group(group_id)
    try:
        await client.send_message(
            group_id, "⚠️ This bot has been removed from this group by the administrator."
        )
        await client.leave_chat(group_id)
    except Exception as e:
        logger.warning(f"Could not leave group {group_id}: {e}")


# ── INPUT HANDLER for group manager states ────────────────────────────────────


@Client.on_message(
    filters.private & filters.text & filters.user(ADMIN_ID),
    group=-1,  # must win the race against filter.py's auto_filter — see admin.py's
    # matching catch_admin_input handler for the full explanation.
)
async def gm_input_handler(client: Client, message: Message):
    admin_id = message.from_user.id
    state = await get_state(admin_id)

    if not state or not state.startswith("gm_"):
        raise ContinuePropagation
    # Bot commands (/stats, /cancel, …) are never a typed value.
    if message.text.startswith("/"):
        raise ContinuePropagation

    async def respond(text, *, parse_mode=None, reply_markup=None):
        await finish_prompt(
            client,
            admin_id,
            text,
            back_callback=GROUPS,
            back_label="◀ Groups & Broadcast",
            fallback_message=message,
            parse_mode=parse_mode,
            reply_markup=reply_markup or _BACK_BTN,
        )

    if message.text.strip().lower() == "cancel":
        await restore_prompt(client, admin_id, fallback_message=message)
        await delete_prompt_input(message)
        raise StopPropagation

    if state == "gm_find":
        query = message.text.strip()
        groups = await db.get_all_groups()
        matched = [
            g for g in groups if query == str(g["_id"]) or query.lower() in str(g.get("title", "")).lower()
        ]
        if not matched:
            await respond(
                f"❌ No groups found matching <code>{_html(query)}</code>.",
                parse_mode=ParseMode.HTML,
            )
            raise StopPropagation
        rows = _group_buttons(matched[:10]) + [[back_btn(GROUPS)]]
        await respond(
            f"🔍 <b>Found {len(matched)} group(s)</b>"
            + (" (first 10 shown)" if len(matched) > 10 else "")
            + ". Tap one to ban, whitelist or set auto-delete.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )

    elif state.startswith("gm_autodel#"):
        try:
            group_id = int(state.split("#")[1])
        except (ValueError, IndexError):
            await respond("❌ Session error. Please try again.")
            raise StopPropagation
        back = screen([], back=f"gm_view_settings#{group_id}", back_label="Group")
        try:
            minutes = int(message.text.strip())
            if minutes == 0:
                # Remove per-group override — use global default
                await db.update_group(group_id, {"settings.auto_delete_time": None})
                await respond(f"✅ Group `{group_id}` will now use the **global auto-delete setting**.", reply_markup=back)
            elif 1 <= minutes <= 60:
                await db.update_group(group_id, {"settings.auto_delete_time": minutes * 60})
                await respond(f"✅ Auto-delete for group `{group_id}` set to **{minutes} minute(s)**.", reply_markup=back)
            else:
                await respond("❌ Value must be 0–60 minutes.", reply_markup=back)
        except ValueError:
            await respond("❌ Send a plain number like `5`.", reply_markup=back)

    else:
        raise ContinuePropagation
    raise StopPropagation
