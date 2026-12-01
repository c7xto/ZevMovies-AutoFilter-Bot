import hashlib
import logging
import re
import secrets
import time
from dotenv import load_dotenv
from pyrogram import Client, ContinuePropagation, StopPropagation, filters
from pyrogram.errors import MessageNotModified
from pyrogram.types import Message, InlineKeyboardButton, CallbackQuery
from plugins.mobile_ui import MobileInlineKeyboardMarkup as InlineKeyboardMarkup
from pyrogram.enums import ParseMode
from database.db import db
from database.local_state import local_state
from plugins.state import clear_state, get_state
from plugins.task_supervisor import TaskConflict, supervisor
from plugins.callbacks import answer_callback_safely
from plugins.workload import background_turn
from plugins.admin_ui import LIBRARY, back_btn, next_btn, open_prompt, screen
from plugins.ui_helpers import (
    begin_prompt,
    delete_prompt_input,
    finish_prompt,
    restore_prompt,
)
from utils import ADMIN_ID, _html, report_internal_error

load_dotenv()

logger = logging.getLogger(__name__)

_BACK_BTN = screen([], back=LIBRARY)

_DUPLICATE_REPORT_TTL = 30 * 60


async def _get_duplicate_report(admin_id: int):
    return await local_state.get_json("duplicate-report", admin_id)


async def _set_duplicate_report(admin_id: int, report: dict):
    await local_state.set_json("duplicate-report", admin_id, report, _DUPLICATE_REPORT_TTL)


async def _clear_duplicate_report(admin_id: int):
    await local_state.delete("duplicate-report", admin_id)


# ── SEARCH & DELETE ───────────────────────────────────────────────────────────


@Client.on_callback_query(filters.regex(r"^fm_search$") & filters.user(ADMIN_ID))
async def fm_search_prompt(client: Client, callback: CallbackQuery):
    await begin_prompt(
        callback,
        "fm_search",
        "🔍 **File Search**\n\nSend the movie or file name to search.",
    )


@Client.on_message(filters.command("filesearch") & filters.private & filters.user(ADMIN_ID))
async def filesearch_cmd(client: Client, message: Message):
    if len(message.command) < 2:
        return await message.reply_text("⚠️ **Usage:** `/filesearch [query]`")
    query = " ".join(message.command[1:])
    await _do_file_search(client, message, query)


async def _do_file_search(client, message_obj, query):
    status = await message_obj.reply_text(
        f"🔍 Searching for <code>{_html(query)}</code>...",
        parse_mode=ParseMode.HTML,
    )
    results = await db.admin_search_files(query, limit=15)

    if not results:
        await status.edit_text(
            f"❌ No files found for <code>{_html(query)}</code>.",
            parse_mode=ParseMode.HTML,
            reply_markup=_BACK_BTN,
        )
        return

    await status.delete()

    for file_doc in results:
        size_mb = file_doc.get("file_size", 0) / (1024 * 1024)
        size_str = f"{size_mb:.1f} MB"
        cluster = file_doc.get("_cluster", "?")
        name = file_doc.get("file_name", "Unknown")
        obj_id = str(file_doc["_id"])

        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🗑 Delete", callback_data=f"fm_del#{obj_id}"),
                    InlineKeyboardButton("✏ Edit Search Name", callback_data=f"fm_rename#{obj_id}"),
                ]
            ]
        )

        await message_obj.reply_text(
            f"📄 <code>{_html(name)}</code>\n"
            f"💿 Size: <code>{size_str}</code>  •  Cluster: <code>{cluster}</code>\n"
            f"🆔 <code>{obj_id}</code>",
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
        )


@Client.on_callback_query(filters.regex(r"^fm_del#") & filters.user(ADMIN_ID))
async def fm_delete_file(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "Deleting…")
    obj_id = callback.data.split("#")[1]
    if await db.delete_file_by_obj_id(obj_id):
        await callback.message.delete()
    else:
        await callback.message.edit_text("❌ File not found — it may already be deleted.")


# ── RENAME ────────────────────────────────────────────────────────────────────


@Client.on_callback_query(filters.regex(r"^fm_rename#") & filters.user(ADMIN_ID))
async def fm_rename_prompt(client: Client, callback: CallbackQuery):
    obj_id = callback.data.split("#")[1]
    await begin_prompt(
        callback,
        f"fm_rename#{obj_id}",
        f"✏️ **Edit Search Name**\n\nFile ID: `{obj_id}`\n\n"
        "Send the new name used by search and result labels. This does not rename "
        "the Telegram file users download.",
    )


# ── FIND DUPLICATES ───────────────────────────────────────────────────────────


@Client.on_callback_query(filters.regex(r"^fm_duplicates$") & filters.user(ADMIN_ID))
async def fm_duplicates(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "🔎 Starting safe scan…")
    await callback.message.edit_text(
        "🧬 **Duplicate Report • Starting**\n\nThis is a report-only scan. Nothing will be deleted."
    )

    # Run in background so it doesn't timeout
    try:
        supervisor.spawn(
            _run_duplicate_scan(client, callback.message, callback.from_user.id),
            key="maintenance:duplicate-scan",
            owner=f"admin:{callback.from_user.id}",
            resources=("movie-catalog",),
            drain_on_shutdown=True,
        )
    except TaskConflict as exc:
        await callback.message.edit_text(f"⚠️ **Scan not started:** `{exc}`")


@Client.on_callback_query(filters.regex(r"^fm_dupes_page#") & filters.user(ADMIN_ID))
async def fm_dupes_page(client: Client, callback: CallbackQuery):
    """Handles pagination for the duplicate files list."""
    try:
        page = int(callback.data.split("#")[1])
    except (ValueError, IndexError):
        return await answer_callback_safely(callback, "❌ Malformed callback.", show_alert=True)
    await answer_callback_safely(callback)
    report = await _get_duplicate_report(callback.from_user.id)
    if not report:
        await callback.message.edit_text(
            "⚠️ Scan results expired. Please re-run duplicate scan.", reply_markup=_BACK_BTN
        )
        return
    await _show_dupes_page(callback, report, page=page)


@Client.on_callback_query(filters.regex(r"^fm_dupes_cleanup$") & filters.user(ADMIN_ID))
async def fm_verified_cleanup_prompt(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback)
    report = await _get_duplicate_report(callback.from_user.id)
    if not report:
        await callback.message.edit_text(
            "⚠️ Scan results expired. Run the duplicate report again.",
            reply_markup=_BACK_BTN,
        )
        return
    exact_extras = int(report["summary"].get("exact_extras", 0))
    if exact_extras <= 0:
        await callback.message.edit_text(
            "✅ No Telegram-verified exact copies were found.",
            reply_markup=_BACK_BTN,
        )
        return
    await callback.message.edit_text(
        "🧹 **Verified Exact Cleanup**\n\n"
        f"Telegram proved `{exact_extras:,}` rows point to media already stored "
        "elsewhere in your database.\n\n"
        "✅ One database row will be kept for every Telegram file.\n"
        "✅ Only extra MongoDB rows will be removed.\n"
        "✅ Telegram channel files and messages will not be touched.\n"
        "🔒 Yellow metadata-only matches will not be touched.\n\n"
        "Continue with the strict cleanup?",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"✅ Remove {exact_extras:,} exact copies",
                        callback_data="fm_dupes_cleanup_confirm",
                    )
                ],
                [back_btn(LIBRARY)],
            ]
        ),
    )


@Client.on_callback_query(filters.regex(r"^fm_dupes_cleanup_confirm$") & filters.user(ADMIN_ID))
async def fm_verified_cleanup_confirm(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "🧹 Starting verified cleanup…")
    status = await callback.message.edit_text(
        "🧹 **Verified Exact Cleanup • Starting**\n\n"
        "Preparing the survivor list. Yellow matches remain protected."
    )
    try:
        supervisor.spawn(
            _run_verified_cleanup(status, callback.from_user.id),
            key="maintenance:verified-duplicate-cleanup",
            owner=f"admin:{callback.from_user.id}",
            resources=("movie-catalog",),
            drain_on_shutdown=True,
        )
    except TaskConflict as exc:
        await status.edit_text(f"⚠️ **Cleanup not started:** `{exc}`")


async def _quiet_edit(message, text):
    """A progress line that cannot be shown must not stop the work."""
    try:
        await message.edit_text(text)
    except Exception as error:
        logger.info("Progress not shown: %s", type(error).__name__)


async def _run_verified_cleanup(status_msg, admin_id):
    last_update = 0.0
    latest = {"scanned": 0, "deleted": 0, "total": 0}

    async def show_progress(progress):
        nonlocal last_update, latest
        latest = progress
        now = time.monotonic()
        if now - last_update < 3.0:
            return
        last_update = now
        scanned = int(progress.get("scanned", 0))
        total = max(scanned, int(progress.get("total", 0)))
        deleted = int(progress.get("deleted", 0))
        elapsed = max(0.1, float(progress.get("elapsed", 0.1)))
        speed = scanned / elapsed
        remaining = max(0, total - scanned)
        eta = int(remaining / speed) if speed > 0 else 0
        percent = min(100.0, scanned * 100 / max(1, total))
        filled = min(10, int(percent / 10))
        bar = "▰" * filled + "▱" * (10 - filled)
        eta_text = "Calculating…" if speed <= 0 else f"{eta // 60}m {eta % 60}s"
        await _quiet_edit(
            status_msg,
            "🧹 **Verified Exact Cleanup • Running**\n\n"
            f"`{bar}`  **{percent:.1f}%**\n"
            f"📂 Cluster `{progress.get('cluster', 1)}/"
            f"{progress.get('clusters', 1)}`\n"
            f"🔎 Checked  `{scanned:,} / {total:,}`\n"
            f"🗑 Removed  `{deleted:,}` verified copies\n"
            f"⚡ Speed    `{speed:,.0f} files/s`\n"
            f"⌛ ETA      `{eta_text}`\n\n"
            "🔒 One copy is kept • yellow matches are untouched"
        )

    try:
        result = await db.delete_verified_duplicates(show_progress)
        await _clear_duplicate_report(admin_id)
        await status_msg.edit_text(
            "✅ **Verified Exact Cleanup Complete**\n\n"
            f"🗑 Removed: `{result['deleted']:,}` exact copies\n"
            f"📚 Remaining: `{result['remaining']:,}` files\n\n"
            "🔒 Metadata-only possible matches were not touched.\n"
            "📢 Telegram channel messages were not touched.",
            reply_markup=_BACK_BTN,
        )
    except Exception as error:
        reference = report_internal_error(logger, "verified_duplicate_cleanup", error)
        await status_msg.edit_text(
            "❌ **Verified Cleanup Stopped Safely**\n\n"
            f"Checked: `{int(latest.get('scanned', 0)):,}`\n"
            f"Removed before stop: `{int(latest.get('deleted', 0)):,}`\n"
            "A verified survivor was always kept. Run the report again to resume.\n\n"
            f"Reference: `{reference}`",
            reply_markup=_BACK_BTN,
        )


async def _run_duplicate_scan(client, status_msg, admin_id):
    last_update = 0.0

    async def show_progress(progress):
        nonlocal last_update
        # The scan yields every bounded database batch while interactive
        # searches or callbacks are active. UI edits remain throttled below,
        # but the workload gate is consulted on every progress callback.
        await background_turn("duplicate_scan")
        now = time.monotonic()
        if now - last_update < 3.0 and int(progress.get("scanned", 0)) > 0:
            return
        last_update = now
        scanned = int(progress.get("scanned", 0))
        total = max(scanned, int(progress.get("total", 0)))
        overall_scanned = int(progress.get("overall_scanned", scanned))
        overall_total = max(overall_scanned, int(progress.get("overall_total", total)))
        elapsed = max(0.1, float(progress.get("elapsed", 0.1)))
        phase_elapsed = max(0.1, float(progress.get("phase_elapsed", elapsed)))
        speed = scanned / phase_elapsed
        overall_speed = overall_scanned / elapsed
        remaining = max(0, overall_total - overall_scanned)
        eta = int(remaining / overall_speed) if overall_speed > 0 else 0
        phase_key = progress.get("phase", "exact")
        phase_names = {
            "exact": ("Checking exact copies", 1),
            "probable": ("Checking possible matches", 2),
            "labels": ("Preparing clean file names", 3),
        }
        phase, phase_number = phase_names.get(phase_key, ("Scanning safely", 1))
        percent = min(100.0, overall_scanned * 100 / max(1, overall_total))
        filled = min(10, int(percent / 10))
        progress_bar = "▰" * filled + "▱" * (10 - filled)
        if not remaining:
            eta_text = "Finishing…"
        elif overall_speed <= 0:
            eta_text = "Calculating…"
        else:
            eta_text = f"About {eta // 60}m {eta % 60}s"
        await status_msg.edit_text(
            f"🧬 **Duplicate Report • {phase}**\n\n"
            f"`{progress_bar}`  **{percent:.1f}%**\n"
            f"📂 Phase `{phase_number}/3` • Cluster "
            f"`{progress.get('cluster', 1)}/{progress.get('clusters', 1)}`\n"
            f"📨 This phase  `{scanned:,} / {total:,}`\n"
            f"⚡ Live speed  `{speed:,.0f} files/s`\n"
            f"⌛ Time left   `{eta_text}`\n\n"
            f"🔒 Report only • no files will be deleted"
        )

    try:
        report = await db.scan_duplicate_report(show_progress)
        dupes = report["groups"]
        summary = report["summary"]

        if not summary["exact_groups"] and not summary["probable_groups"]:
            await status_msg.edit_text(
                f"✅ **Duplicate Report Complete**\n\n"
                f"📨 Scanned: `{summary['scanned']:,}` files\n"
                f"🧬 No exact or probable duplicates found.\n\n"
                f"🔒 No files were changed.",
                reply_markup=_BACK_BTN,
            )
            return

        await _set_duplicate_report(admin_id, report)
        await _show_dupes_page(status_msg, report, page=0)

    except RuntimeError as error:
        public_runtime_errors = (
            "host storage is full",
            "complete duplicate report cannot start",
        )
        if any(marker in str(error).casefold() for marker in public_runtime_errors):
            await status_msg.edit_text(
                f"❌ **Duplicate Report Paused**\n\n{error}\n\n🔒 Nothing was deleted or changed.",
                reply_markup=_BACK_BTN,
            )
            return
        reference = report_internal_error(logger, "duplicate_scan", error)
        await status_msg.edit_text(
            f"❌ Duplicate scan failed. Reference: `{reference}`",
            reply_markup=_BACK_BTN,
        )
    except Exception as error:
        reference = report_internal_error(logger, "duplicate_scan", error)
        await status_msg.edit_text(
            f"❌ Duplicate scan failed. Reference: `{reference}`", reply_markup=_BACK_BTN
        )


async def _show_dupes_page(msg_or_callback, report, page=0):
    """Show a paginated, report-only duplicate summary."""
    dupes = report["groups"]
    summary = report["summary"]
    per_page = 8
    total = len(dupes)
    start = page * per_page
    end = min(start + per_page, total)
    page_dupes = dupes[start:end]

    total_pages = max(1, (total + per_page - 1) // per_page)
    text = (
        f"🧬 **Duplicate Report • Page {page + 1}/{total_pages}**\n\n"
        f"📨 Scanned: `{summary['scanned']:,}` files\n"
        f"🟢 Confirmed exact copies: `{summary['exact_groups']:,}` groups • "
        f"`{summary['exact_extras']:,}` extra copies\n"
        f"🟡 Review only, not duplicates: `{summary['probable_groups']:,}` groups • "
        f"`{summary['probable_matches']:,}` matches\n\n"
        f"🔒 **Nothing was deleted during this report.**\n"
        f"Only green Telegram-verified copies can be cleaned.\n"
        f"Large yellow counts are expected; they are similar labels, not "
        f"confirmed copies, and remain protected.\n\n"
    )

    buttons = []
    for dupe in page_dupes:
        name = dupe["name"][:35]
        count = dupe["count"]
        dtype = dupe.get("type", "exact")
        type_icon = "🟢" if dtype == "exact" else "🟡"
        size_mb = dupe.get("size", 0) / (1024 * 1024)
        size_str = f"{size_mb:.0f}MB" if size_mb > 0 else ""
        label = "copies" if dtype == "exact" else "possible matches"
        text += f"{type_icon} `{name[:30]}` — {count} {label}  {size_str}\n"
        if dupe.get("truncated"):
            text += "  ℹ️ Only part of this large group is shown.\n"

    # Pagination
    nav = []
    if page > 0:
        nav.append(back_btn(f"fm_dupes_page#{page - 1}", "Prev"))
    if end < total:
        nav.append(next_btn("Next ▶", f"fm_dupes_page#{page + 1}"))
    if nav:
        buttons.append(nav)

    if int(summary.get("exact_extras", 0)) > 0:
        buttons.append(
            [
                InlineKeyboardButton(
                    f"🧹 Remove {summary['exact_extras']:,} verified copies",
                    callback_data="fm_dupes_cleanup",
                )
            ]
        )

    buttons.append([back_btn(LIBRARY)])

    try:
        if hasattr(msg_or_callback, "edit_text"):
            await msg_or_callback.edit_text(text, reply_markup=InlineKeyboardMarkup(buttons))
        else:
            await msg_or_callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(buttons))
    except Exception:
        pass


# ── KEYWORD CLEANUP ───────────────────────────────────────────────────────────
# The admin's text is searched as a literal keyword (re.escape), never as a raw
# regex. The preview stores the exact pattern server-side under a short random
# id; buttons carry only that id, so no user text ever enters callback data.

_PATTERN_NS = "fm-pattern"
_PATTERN_TTL = 10 * 60
# A bare "cam" counts only as a whole word after the year, where release tags
# stand: "Scam 1992", "The Cameraman" and the film "Cam (2018)" are kept.
CAM_PRESET = (
    r"camrip|hdcam|hqcam|predvd|tsrip|1xbet"
    r"|(?<!\d)(?:19|20)\d{2}(?!\d).*(?<![a-z0-9])cam(?![a-z0-9])"
)
CAM_LABEL = "CAM / PreDVD / HDCAM / TSRip / 1xBet"


def keyword_pattern(text: str) -> str:
    return re.escape(text.strip())


async def store_pattern(admin_id: int, pattern: str, label: str, count: int) -> str:
    key = secrets.token_hex(4)
    await local_state.set_json(
        _PATTERN_NS, key, {"admin": admin_id, "pattern": pattern, "label": label, "count": count}, _PATTERN_TTL
    )
    return key


def _preview(label: str, count: int, key: str, samples=()):
    names = "".join(f"• <code>{_html(name[:90])}</code>\n" for name in samples)
    text = (
        "🧹 <b>Keyword cleanup • preview</b>\n\n"
        f"Matches: <code>{_html(label)}</code>\n"
        f"Files that would be removed from the database: <b>{count:,}</b>\n\n"
        + (f"Examples:\n{names}\n" if names else "")
        + "Telegram channel posts are not touched. Delete these rows?"
    )
    markup = screen(
        [[InlineKeyboardButton(f"🗑 Delete {count:,} files", callback_data=f"fm_bulkconfirm#{key}")]],
        back=LIBRARY,
    )
    return text, markup


async def _pattern_preview(admin_id: int, pattern: str, label: str):
    count = await db.count_by_pattern(pattern)
    if count == 0:
        return f"✅ No files match <code>{_html(label)}</code>. Nothing to delete.", _BACK_BTN
    key = await store_pattern(admin_id, pattern, label, count)
    return _preview(label, count, key, await db.sample_names_by_pattern(pattern))


@Client.on_callback_query(filters.regex(r"^fm_quickpurgecam$") & filters.user(ADMIN_ID))
async def fm_quickpurge_cam(client: Client, callback: CallbackQuery):
    """One-tap CAM/PreDVD preset — replaces the old /purge_cams command."""
    await answer_callback_safely(callback)
    await clear_state(callback.from_user.id)
    text, markup = await _pattern_preview(callback.from_user.id, CAM_PRESET, CAM_LABEL)
    await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)


@Client.on_callback_query(filters.regex(r"^fm_bulkdelete$") & filters.user(ADMIN_ID))
async def fm_bulkdelete_prompt(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback)
    await open_prompt(
        callback,
        "fm_bulkdelete",
        "🧹 <b>Keyword cleanup</b>\n\n"
        "Send a word or phrase. Files whose name contains it (any case) are counted first; "
        "nothing is deleted before you confirm.\n\n"
        "Examples: <code>HDCAM</code> · <code>480p Tamil</code>",
        screen(
            [
                [InlineKeyboardButton(f"⚡ {CAM_LABEL}", callback_data="fm_quickpurgecam")],
                [InlineKeyboardButton("✕ Cancel", callback_data=LIBRARY)],
            ]
        ),
        parse_mode=ParseMode.HTML,
    )


@Client.on_callback_query(filters.regex(r"^fm_bulkconfirm#") & filters.user(ADMIN_ID))
async def fm_bulk_confirm(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "Checking…")
    key = callback.data.split("#", 1)[1]
    stored = await local_state.get_json(_PATTERN_NS, key)
    if not stored or stored.get("admin") != callback.from_user.id:
        await callback.message.edit_text(
            "⌛ This preview expired. Nothing was deleted. Run the cleanup again.", reply_markup=_BACK_BTN
        )
        return
    current = await db.count_by_pattern(stored["pattern"])
    if current > stored["count"]:
        # More files match than the admin approved: show the new count first.
        await local_state.delete(_PATTERN_NS, key)
        new_key = await store_pattern(callback.from_user.id, stored["pattern"], stored["label"], current)
        samples = await db.sample_names_by_pattern(stored["pattern"])
        text, markup = _preview(stored["label"], current, new_key, samples)
        await callback.message.edit_text(
            "⚠️ More files match now than in the preview. Nothing was deleted.\n\n" + text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
        )
        return
    await local_state.delete(_PATTERN_NS, key)
    await callback.message.edit_text(
        f"🗑 Deleting files matching <code>{_html(stored['label'])}</code>…", parse_mode=ParseMode.HTML
    )
    deleted = await db.purge_by_pattern(stored["pattern"])
    await callback.message.edit_text(
        f"✅ <b>Keyword cleanup done</b>\n\n🗑 Removed <code>{deleted:,}</code> files matching "
        f"<code>{_html(stored['label'])}</code>",
        reply_markup=_BACK_BTN,
        parse_mode=ParseMode.HTML,
    )


# ── TOP MISSING FILES ─────────────────────────────────────────────────────────


def _missed_key(query_id) -> str:
    """16-hex digest of a missed-search id, safe inside 64-byte callback data."""
    return hashlib.sha1(str(query_id).encode("utf-8")).hexdigest()[:16]


async def _show_missing(callback):
    try:
        missed = await db.get_top_missed(limit=15)
        if not missed:
            await callback.message.edit_text(
                "📋 **Top Missing Files**\n\nNo missed searches recorded yet.", reply_markup=_BACK_BTN
            )
            return

        buttons = []
        text = "📋 <b>Top Missing Files</b> <i>(most searched, not in DB)</i>\n\n"
        for i, entry in enumerate(missed, 1):
            title = entry.get("original", entry["_id"])
            text += f"{i}. <code>{_html(title)}</code> — <b>{entry['count']}x</b>\n"
            buttons.append(
                [
                    InlineKeyboardButton(
                        f"✅ Mark Fulfilled — {title[:20]}",
                        callback_data=f"fm_clear_missed#{_missed_key(entry['_id'])}",
                    )
                ]
            )

        buttons.append([back_btn(LIBRARY)])
        await callback.message.edit_text(
            text,
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode=ParseMode.HTML,
        )
    except MessageNotModified:
        pass
    except Exception as error:
        reference = report_internal_error(logger, "missing_files", error)
        await callback.message.edit_text(
            f"❌ Could not load missing files. Reference: `{reference}`",
            reply_markup=_BACK_BTN,
        )


@Client.on_callback_query(filters.regex(r"^fm_missing$") & filters.user(ADMIN_ID))
async def fm_missing_files(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "Loading…")
    await _show_missing(callback)


@Client.on_callback_query(filters.regex(r"^fm_clear_missed#") & filters.user(ADMIN_ID))
async def fm_clear_missed(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "✅ Removed from missing list.")
    key = callback.data.split("#", 1)[1]
    # Buttons carry a short digest (Telegram caps callback data at 64 bytes and
    # a search text can be longer); find the entry it stands for.
    missed = await db.get_top_missed(limit=50)
    query_id = next((entry["_id"] for entry in missed if _missed_key(entry["_id"]) == key), None)
    if query_id is not None:
        await db.clear_missed_search(query_id)
    await _show_missing(callback)


# ── INPUT HANDLER for file manager states ────────────────────────────────────
# Separate from admin.py's catch_admin_input; ContinuePropagation lets other
# states pass through.


@Client.on_message(
    filters.private & filters.text & filters.user(ADMIN_ID),
    group=-1,  # must win the race against filter.py's auto_filter — see admin.py's
    # matching catch_admin_input handler for the full explanation.
)
async def fm_input_handler(client: Client, message: Message):
    admin_id = message.from_user.id
    state = await get_state(admin_id)

    if not state or not state.startswith("fm_"):
        raise ContinuePropagation
    # Bot commands (/filesearch, /stats, /cancel, …) are never a typed value.
    if message.text.startswith("/"):
        raise ContinuePropagation

    if message.text.strip().lower() == "cancel":
        await restore_prompt(client, admin_id, fallback_message=message)
        await delete_prompt_input(message)
        raise StopPropagation

    if state == "fm_search":
        await restore_prompt(client, admin_id, fallback_message=message)
        await _do_file_search(client, message, message.text.strip())

    elif state == "fm_bulkdelete":
        label = message.text.strip()
        text, markup = await _pattern_preview(admin_id, keyword_pattern(label), label)
        await finish_prompt(
            client,
            admin_id,
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            back_callback=LIBRARY,
            back_label="◀ Library",
            fallback_message=message,
        )

    # fm_rename#<obj_id> — admin sent the new search name
    elif state.startswith("fm_rename#"):
        obj_id = state.split("#")[1]
        new_name = message.text.strip()
        success = await db.update_file_name(obj_id, new_name)
        await finish_prompt(
            client,
            admin_id,
            f"✅ **Search Name Updated**\n\nNew searchable name: `{new_name}`"
            if success
            else "❌ File not found. It may have been deleted already.",
            reply_markup=_BACK_BTN,
            back_callback=LIBRARY,
            back_label="◀ Library",
            fallback_message=message,
        )

    else:
        raise ContinuePropagation
    raise StopPropagation
