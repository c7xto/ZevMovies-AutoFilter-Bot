import re
import time
import secrets
import asyncio
import logging
from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import Message, InlineKeyboardButton, CallbackQuery
from plugins.mobile_ui import MobileInlineKeyboardMarkup as InlineKeyboardMarkup
from database.db import db
from plugins.access_policy import authorize_user_action, enforce_user_action
from plugins.callbacks import answer_callback_safely
from plugins.group_settings import get_group_options, is_group_admin, strip_mention
from plugins.filter import (
    send_smart_log,
    clean_query,
    _display_title,
    _file_button_label,
    _build_results_caption,
    _nav_row,
    _page_window,
    results_markup,
    search_all_results,
)
from plugins import ui_text
from plugins.search_indicator import show_search_indicator, remove_search_indicator
from plugins.telegram_retry import INTERACTIVE_RETRY, telegram_call
from plugins.task_supervisor import TaskConflict, supervisor
from plugins.workload import (
    WorkloadRejected,
    enforce_search_rate_limits,
    interactive_callback,
    search_slot,
    validate_search_query,
)
from utils import _no_preview, _html, html_user_mention


async def _rejected(message, mentioned, error):
    """Limits are only explained to someone who asked the bot, and not for long."""
    if not mentioned:
        return
    notice = await message.reply_text(error.public_message)
    await db.schedule_deletion(notice.chat.id, notice.id, 30)

logger = logging.getLogger(__name__)


def _spawn_group_task(coroutine, key):
    try:
        supervisor.spawn(
            coroutine,
            key=key,
            owner="group_connect",
            drain_on_shutdown=True,
        )
    except TaskConflict:
        logger.info("Group background task skipped key=%s", key)


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _file_url_button(file_doc, bot_username, delete_seconds=None, group_id=None):
    """Plain URL button: opens the bot's private delivery flow directly.
    ``group_id`` tells that flow which group's own join channel to require."""
    delete_value = int(delete_seconds) if delete_seconds else 0
    suffix = f"_d{delete_value}" if delete_value else ""
    if group_id is not None:
        suffix += f"_g{int(group_id)}"
    return InlineKeyboardButton(
        _file_button_label(file_doc),
        url=f"https://t.me/{bot_username}?start=file_{file_doc['_id']}{suffix}",
    )


def _build_group_buttons(
    page_files,
    client_username,
    session_id,
    page,
    total,
    total_pages,
    delete_seconds=None,
    group_id=None,
):
    """Same rows as private search; file buttons are direct DM deep links."""
    buttons = [
        [_file_url_button(file_doc, client_username, delete_seconds, group_id)] for file_doc in page_files
    ]
    nav = _nav_row("grppage", session_id, page, total_pages)
    if nav:
        buttons.append(nav)
    return buttons


def _build_caption(query, total, page, total_pages, first_name="", more=False):
    return _build_results_caption(query, total, page, total_pages, first_name, more=more)


def _group_delete_seconds(config: dict, group) -> int:
    """Per-group override (Group Manager) wins over the global default."""
    custom = (group.get("settings", {}) if group else {}).get("auto_delete_time")
    return int(custom) if custom else int(config.get("auto_delete_time", 300))


def _is_whitelist_ok(config: dict, group_doc) -> bool:
    """True if this group may interact with the bot under the current
    whitelist/blacklist mode. In blacklist mode (default) every non-banned
    group is allowed; in whitelist mode only groups explicitly marked
    `whitelisted` in connected_groups are."""
    if config.get("group_whitelist_mode", "blacklist") != "whitelist":
        return True
    return bool(group_doc and group_doc.get("whitelisted", False))


# ─── Bot added to group ───────────────────────────────────────────────────────


@Client.on_message(filters.group & filters.new_chat_members)
async def auto_connect_group(client: Client, message: Message):
    bot_id = client.me.id
    for member in message.new_chat_members:
        if member.id != bot_id:
            continue

        if await db.is_group_banned(message.chat.id):
            try:
                await client.leave_chat(message.chat.id)
            except Exception:
                pass
            return

        config = await db.get_config()
        if (
            not await db.is_group_whitelisted(message.chat.id)
            and config.get("group_whitelist_mode", "blacklist") == "whitelist"
        ):
            try:
                await client.leave_chat(message.chat.id)
            except Exception:
                pass
            _spawn_group_task(
                send_smart_log(
                    client,
                    f"🔒 **#WhitelistBlocked**\n\n📌 {message.chat.title}\n"
                    f"🆔 `{message.chat.id}`\n\n"
                    f"Whitelist mode is ON and this group isn't approved — left automatically. "
                    f"Whitelist it in Group Manager, then re-add the bot.",
                ),
                f"log:whitelist:{message.chat.id}:{time.monotonic_ns()}",
            )
            return

        await db.add_group(message.chat.id, message.chat.title)

        try:
            total_members = await client.get_chat_members_count(message.chat.id)
            added_by = html_user_mention(message.from_user) if message.from_user else "Unknown"
            _spawn_group_task(
                send_smart_log(
                    client,
                    "🏘 <b>#NewGroup</b>\n\n"
                    f"📌 {_html(message.chat.title)}\n"
                    f"🆔 <code>{message.chat.id}</code>\n"
                    f"👥 <code>{total_members}</code> members\n"
                    f"👤 Added by: {added_by}",
                    parse_mode=ParseMode.HTML,
                ),
                f"log:new-group:{message.chat.id}:{time.monotonic_ns()}",
            )
        except Exception as e:
            logger.error(f"New group log failed: {e}")

        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🤖 Search Movies", url=f"https://t.me/{client.me.username}")]]
        )
        await message.reply_text(
            f"🎬 <b>{ui_text.BRAND} is ready</b>\n\n"
            f"I stay quiet while you chat. To search, mention me with a title:\n"
            f"<code>@{client.me.username} Leo 2023</code>\n\n"
            f"Group admins: /settings",
            reply_markup=keyboard,
            parse_mode=ParseMode.HTML,
        )
        break


# ─── Group text search ────────────────────────────────────────────────────────


@Client.on_message(filters.group & filters.text & ~filters.command(["start", "help", "settings"]))
async def group_search(client: Client, message: Message):
    if not message.from_user:
        return
    # Commands belong to command handlers (or other bots), never to the
    # movie-search pipeline. This also covers /command@other_bot forms that a
    # fixed command exclusion list cannot enumerate safely.
    if (message.text or "").lstrip().startswith("/"):
        return

    mentioned, raw_query = strip_mention(message.text, client.me.username)
    options = await get_group_options(message.chat.id)
    if options["quiet"] and not mentioned:
        return

    access = await authorize_user_action(message.from_user.id, "group_search")
    if not access.allowed:
        return

    if await db.is_group_banned(message.chat.id):
        try:
            await client.leave_chat(message.chat.id)
        except Exception:
            pass
        return

    config = access.config
    group = await db.get_group(message.chat.id)
    if not _is_whitelist_ok(config, group):
        try:
            await client.leave_chat(message.chat.id)
        except Exception:
            pass
        return

    query = clean_query(raw_query)
    if mentioned and not query:
        hint = await message.reply_text(
            f"🔎 Type a title after my name:\n<code>@{client.me.username} Leo 2023</code>",
            parse_mode=ParseMode.HTML,
        )
        await db.schedule_deletion(hint.chat.id, hint.id, 60)
        return

    chat_words = {
        "hi",
        "hello",
        "hey",
        "bro",
        "thanks",
        "thank you",
        "pls",
        "admin",
        "help",
        "ok",
        "okay",
        "good",
        "morning",
        "night",
    }
    if not mentioned and (raw_query.lower() in chat_words or len(raw_query) < 2):
        if not options["clean_chat"] or await is_group_admin(client, message.chat.id, message.from_user.id):
            return
        try:
            await message.delete()
            warning = await message.reply_text(
                f"⚠️ {html_user_mention(message.from_user)}, "
                f"<b>No Chatting Allowed.</b>\n"
                f"<blockquote>Type a Movie or Series name only.</blockquote>",
                parse_mode=ParseMode.HTML,
            )
            await db.schedule_deletion(warning.chat.id, warning.id, 5)
        except Exception:
            pass
        return

    if not query:
        return

    try:
        query = validate_search_query(query)
        await enforce_search_rate_limits(message.from_user.id, message.chat.id)
    except WorkloadRejected as exc:
        return await _rejected(message, mentioned, exc)

    indicator = await show_search_indicator(client, message.chat.id)
    start_time = time.time()
    try:
        async with search_slot("group_search"):
            found = await search_all_results(query)
        results = found["results"]
    except WorkloadRejected as exc:
        await remove_search_indicator(indicator)
        return await _rejected(message, mentioned, exc)
    except Exception:
        await remove_search_indicator(indicator)
        raise
    # increment_group_search has no internal try/except, unlike the other
    # fire-and-forget calls in this file — a transient Mongo error here would
    # otherwise vanish into asyncio's default "Task exception was never
    # retrieved" log instead of reaching the admin log channel.
    _spawn_group_task(
        db.increment_group_search(message.chat.id),
        f"metric:group-search:{message.chat.id}:{message.id}",
    )
    _del_secs = _group_delete_seconds(config, group)

    # ── No results ────────────────────────────────────────────────────────────
    if not results:
        await remove_search_indicator(indicator)
        should_alert = await db.log_missed_search(query, message.from_user.id)
        if should_alert:
            _spawn_group_task(
                send_smart_log(
                    client,
                    "❌ <b>#MissedSearch</b>\n\n"
                    f"🎬 <code>{_html(query)}</code>\n"
                    f"👤 {html_user_mention(message.from_user)}\n"
                    "📍 Group Chat",
                    parse_mode=ParseMode.HTML,
                ),
                f"log:missed-group:{message.chat.id}:{time.monotonic_ns()}",
            )

        safe_query = re.sub(r"[^a-zA-Z0-9]", "_", query)[:40]
        suggestion_rows = [
            [
                InlineKeyboardButton(
                    f"💡 {_display_title(title)[0][:40]}",
                    url=f"https://t.me/{client.me.username}?start=search_"
                    + re.sub(r"[^a-zA-Z0-9]", "_", title)[:40],
                )
            ]
            for title in await db.get_prefix_suggestions(query, limit=3)
        ]
        markup = InlineKeyboardMarkup(
            suggestion_rows
            + [
                [
                    InlineKeyboardButton(
                        "📝 Request This Movie",
                        url=f"https://t.me/{client.me.username}?start=req_{safe_query}",
                    ),
                    InlineKeyboardButton(
                        "🔍 Search Guide", url=f"https://t.me/{client.me.username}?start=help"
                    ),
                ]
            ]
        )
        not_found_msg = await message.reply_text(
            ui_text.no_results_text(query),
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            **_no_preview(),
        )
        await db.schedule_deletion(not_found_msg.chat.id, not_found_msg.id, min(_del_secs, 60))  # chat in groups lands here; keep it brief
        return

    # ── Results found ─────────────────────────────────────────────────────────
    time_taken = time.time() - start_time
    await db.clear_old_searches()

    session_id = secrets.token_urlsafe(9)
    sorted_files = results
    speed = f"{time_taken:.3f}s"

    session_data = {
        "results": sorted_files,
        "total": found["total"],
        "capped": found["capped"],
        "query": query,
        "speed": speed,
        "time": time.time(),
        "auto_delete_time": _del_secs,
        "is_group": True,
        "group_chat_id": message.chat.id,
        "user_id": message.from_user.id,
        "first_name": message.from_user.first_name or "",
    }
    await db.save_search(session_id, session_data, ttl=max(600, _del_secs))

    # Build page 0
    total = found["total"]
    page_files, _, total_pages = _page_window(sorted_files, 0)

    caption = _build_caption(
        query, total, 0, total_pages, message.from_user.first_name or "", more=found["capped"]
    )
    buttons = _build_group_buttons(
        page_files,
        client.me.username,
        session_id,
        0,
        total,
        total_pages,
        delete_seconds=_del_secs,
        group_id=message.chat.id,
    )
    # Raw markup: the [Back] [x / y] [Next] row must stay on one line.
    markup = results_markup(buttons)

    await remove_search_indicator(indicator)

    # Send the finished card directly.  Kurigram can wait indefinitely when
    # editing a just-sent group message on some MTProto sessions; that left
    # users staring at "Searching…" forever even though results were ready.
    # A bounded direct send avoids that edit round-trip entirely.
    try:
        result_msg = await asyncio.wait_for(
            telegram_call(
                lambda: message.reply_text(
                    text=caption,
                    reply_markup=markup,
                    parse_mode=ParseMode.HTML,
                    **_no_preview(),
                ),
                route="group_search_results",
                policy=INTERACTIVE_RETRY,
                retry_safe=True,
                idempotency_key=f"group-results:{message.chat.id}:{message.id}",
            ),
            timeout=20,
        )
    except Exception as exc:
        # Retry with file rows only, avoiding pagination/session controls.
        logger.exception("Full group result-card send failed for %r: %s", query, exc)
        compact_buttons = [
            [_file_url_button(file_doc, client.me.username, _del_secs, message.chat.id)]
            for file_doc in page_files
        ]
        try:
            result_msg = await asyncio.wait_for(
                telegram_call(
                    lambda: message.reply_text(
                        text=caption,
                        reply_markup=InlineKeyboardMarkup(compact_buttons),
                        parse_mode=ParseMode.HTML,
                        **_no_preview(),
                    ),
                    route="group_search_results_compact",
                    policy=INTERACTIVE_RETRY,
                    retry_safe=True,
                    idempotency_key=f"group-compact:{message.chat.id}:{message.id}",
                ),
                timeout=20,
            )
        except Exception as fallback_exc:
            logger.exception(
                "Compact group result-card send also failed for %r: %s",
                query,
                fallback_exc,
            )
            result_msg = await telegram_call(
                lambda: message.reply_text(
                    (
                        f"🎬 <b>{_html(query.title())}</b>\n"
                        f"<blockquote>{total} matches found.</blockquote>\n"
                        f"Open @{client.me.username} privately to get the files."
                    ),
                    parse_mode=ParseMode.HTML,
                ),
                route="group_search_results_text",
                policy=INTERACTIVE_RETRY,
                retry_safe=True,
                idempotency_key=f"group-text:{message.chat.id}:{message.id}",
            )

    await db.schedule_deletion(result_msg.chat.id, result_msg.id, _del_secs)


# ─── Group pagination callback ────────────────────────────────────────────────


@Client.on_callback_query(filters.regex(r"^grppage#"))
@interactive_callback("group_search_pagination", ack=False)
async def handle_group_pagination(client: Client, callback: CallbackQuery):
    # No early ACK: the alerts below are only visible on the first answer.
    if not (await enforce_user_action(callback, "search_navigation", ack=False)).allowed:
        return
    parts = callback.data.split("#")
    try:
        session_id = parts[1]
        page = int(parts[2])
    except (IndexError, ValueError):
        # A client can send arbitrary callback data; a malformed grppage#
        # must not surface as an unhandled handler exception.
        await answer_callback_safely(callback, "⚠️ Session expired. Search again.", show_alert=True)
        return

    data = await db.get_search(session_id)
    if not data:
        await answer_callback_safely(callback, "⚠️ Session expired. Search again.", show_alert=True)
        return
    if data.get("user_id") != callback.from_user.id:
        await answer_callback_safely(
            callback, "Only the person who searched can change this page.", show_alert=True
        )
        return

    results = data["results"]
    query = data["query"]
    total = int(data.get("total") or len(results))
    page_files, page, total_pages = _page_window(results, page)

    caption = _build_caption(
        query, total, page, total_pages, data.get("first_name", ""), more=bool(data.get("capped"))
    )
    buttons = _build_group_buttons(
        page_files,
        client.me.username,
        session_id,
        page,
        total,
        total_pages,
        delete_seconds=data.get("auto_delete_time"),
        group_id=callback.message.chat.id,
    )
    markup = results_markup(buttons)

    try:
        await telegram_call(
            lambda: callback.message.edit_text(
                text=caption,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
                **_no_preview(),
            ),
            route="group_search_pagination",
            policy=INTERACTIVE_RETRY,
            retry_safe=True,
            idempotency_key=(f"group-page:{callback.message.chat.id}:{callback.message.id}:{page}"),
        )
    except MessageNotModified:
        pass
    except Exception as e:
        logger.error(f"Group pagination error: {e}")

    await answer_callback_safely(callback, ui_text.page_toast(page + 1, total_pages))
