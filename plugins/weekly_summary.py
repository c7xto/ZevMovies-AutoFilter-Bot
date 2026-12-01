"""Weekly owner summary: sent every Monday 09:00 Asia/Dubai to every admin."""

import asyncio
import html
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from bson import ObjectId
from pyrogram import Client, filters
from pyrogram.enums import ParseMode

from database.db import db
from database.shard_router import CAPACITY_LIMIT_MB
from plugins.ui_text import bold
from utils import ADMIN_ID

logger = logging.getLogger(__name__)

try:
    TZ = ZoneInfo("Asia/Dubai")
except Exception:  # no tzdata (Windows); Dubai is a fixed UTC+4 with no DST
    TZ = timezone(timedelta(hours=4), "Asia/Dubai")
SEND_HOUR = 9
DB_TIMEOUT = 10
STATE_KEY = "weekly_summary_last_sent"
SEARCH_SNAPSHOT_KEY = "weekly_summary_searches_total"
NA = "n/a"


def week_key(moment: datetime) -> str:
    year, week, _ = moment.astimezone(TZ).isocalendar()
    return f"{year}-W{week:02d}"


def monday_send_time(moment: datetime) -> datetime:
    """Monday 09:00 Dubai of the ISO week containing ``moment``."""
    local = moment.astimezone(TZ)
    monday = (local - timedelta(days=local.weekday())).replace(
        hour=SEND_HOUR, minute=0, second=0, microsecond=0
    )
    return monday


def is_due(now: datetime, last_sent_key: str | None) -> bool:
    """True once this week's Monday 09:00 has passed and this week was not sent."""
    return now >= monday_send_time(now) and last_sent_key != week_key(now)


def seconds_until_next_send(now: datetime) -> float:
    target = monday_send_time(now)
    if now >= target:
        target += timedelta(days=7)
    return (target - now).total_seconds()


async def _safe(awaitable):
    try:
        async with asyncio.timeout(DB_TIMEOUT):
            return await awaitable
    except Exception as exc:
        logger.warning("weekly summary metric failed: %s", type(exc).__name__)
        return None


async def _count_new_users(start_ts: float):
    return await db.users_col.count_documents({"joined": {"$gte": start_ts}})


async def _searches_total():
    cursor = await db.groups_col.aggregate([{"$group": {"_id": None, "n": {"$sum": "$search_count"}}}])
    rows = [row async for row in cursor]
    return int(rows[0]["n"]) if rows else 0


async def _top_missed(start: datetime):
    cursor = (
        db.main_db["missed_searches"]
        .find({"last_searched_at": {"$gte": start}})
        .sort("count", -1)
        .limit(10)
    )
    return [doc async for doc in cursor]


async def _files_added(start: datetime):
    # Files carry no timestamp; the central registry's ObjectId _id encodes insert time.
    return await db.registry_col.count_documents({"_id": {"$gte": ObjectId.from_datetime(start)}})


async def _index_tasks():
    docs = [d async for d in db.indexer_col.find({"state": {"$in": ["queued", "running"]}})]
    out = []
    for doc in docs:
        chat_id = doc["_id"]
        try:
            checkpoint = await db.get_index_progress(chat_id)
        except Exception:
            checkpoint = None
        out.append((chat_id, doc.get("state"), checkpoint))
    return out


async def _snapshot_searches_delta(advance: bool = True):
    """Searches since the previous summary, from a stored cumulative counter.

    ``advance=False`` (the /weekly preview) reads the delta without moving it."""
    total = await _searches_total()
    config = await db.get_config()
    previous = config.get(SEARCH_SNAPSHOT_KEY)
    if advance:
        await db.update_config(SEARCH_SNAPSHOT_KEY, total)
    return None if previous is None else max(0, total - int(previous))


def _cluster_lines() -> list[str]:
    lines = []
    for health in db.shard_health_snapshot():
        size = health.get("size_mb")
        label = f"Cluster {health.get('cluster')}"
        if isinstance(size, (int, float)) and size != float("inf"):
            pct = size / CAPACITY_LIMIT_MB * 100
            warn = " ⚠️" if pct > 80 else ""
            lines.append(f"• {label}: <code>{size:.0f}/{CAPACITY_LIMIT_MB:.0f} MB</code> ({pct:.0f}%){warn}")
        else:
            lines.append(f"• {label}: {NA}")
    return lines or [f"• {NA}"]


def _fmt(value) -> str:
    return NA if value is None else f"{value:,}"


async def build_summary(start: datetime, end: datetime, *, advance_search_snapshot: bool = True) -> str:
    users_new = await _safe(_count_new_users(start.timestamp()))
    users_total = await _safe(db.get_user_count())
    searches = await _safe(_snapshot_searches_delta(advance_search_snapshot))
    missed = await _safe(_top_missed(start))
    files = await _safe(_files_added(start))
    tasks = await _safe(_index_tasks())
    try:
        clusters = _cluster_lines()
    except Exception:
        clusters = [f"• {NA}"]

    rng = f"{start.astimezone(TZ):%d %b} – {end.astimezone(TZ):%d %b %Y}"
    out = [f"📊 {bold('Weekly Summary')}", f"<i>{rng}</i>", ""]
    out += [
        f"👥 {bold('Users')}",
        f"• New this week: <b>{_fmt(users_new)}</b>",
        f"• Total: <b>{_fmt(users_total)}</b>",
        "",
        f"🔍 {bold('Group Searches')}: <b>{_fmt(searches)}</b>",
        "",
        f"❓ {bold('Most missed (asked this week)')}",
    ]
    if missed is None:
        out.append(f"• {NA}")
    elif not missed:
        out.append("• None 🎉")
    else:
        for doc in missed:
            name = html.escape(str(doc.get("original") or doc.get("_id")))
            out.append(f"• {name} — <b>{int(doc.get('count', 0))}</b>")
    out += ["", f"🎬 {bold('Files Added')}: <b>{_fmt(files)}</b>", "", f"🗄 {bold('Clusters')}"]
    out += clusters
    out += ["", f"⚙️ {bold('Indexing')}"]
    if tasks is None:
        out.append(f"• {NA}")
    elif not tasks:
        out.append("• No indexer running")
    else:
        for chat_id, state, checkpoint in tasks:
            out.append(f"• <code>{chat_id}</code>: {html.escape(str(state))}, checkpoint {_fmt(checkpoint)}")
    return "\n".join(out)


async def _claim_week(key: str) -> bool:
    """Atomically record this ISO week as sent; False if already recorded."""
    result = await db.config_col.update_one(
        {"_id": "bot_config", STATE_KEY: {"$ne": key}}, {"$set": {STATE_KEY: key}}
    )
    return result.modified_count == 1


async def _release_week(key: str, config: dict) -> None:
    """Undo a claim whose summary failed, so the next loop retries it; the
    search snapshot goes back too, so the retry counts the same week."""
    await db.config_col.update_one(
        {"_id": "bot_config", STATE_KEY: key}, {"$set": {STATE_KEY: config.get(STATE_KEY)}}
    )
    if config:  # an unread config must not wipe the baseline
        await db.update_config(SEARCH_SNAPSHOT_KEY, config.get(SEARCH_SNAPSHOT_KEY))


def _with_note(text: str) -> str:
    return f"{text}\n\n⚠️ Some numbers could not be read (n/a)." if NA in text else text


async def send_summary(client, start: datetime, end: datetime, *, advance_search_snapshot=True):
    text = _with_note(await build_summary(start, end, advance_search_snapshot=advance_search_snapshot))
    delivered = 0
    for admin_id in ADMIN_ID:
        try:
            await client.send_message(admin_id, text, parse_mode=ParseMode.HTML)
            delivered += 1
        except Exception as exc:
            logger.warning("weekly summary to %s failed: %s", admin_id, type(exc).__name__)
    if ADMIN_ID and not delivered:
        raise RuntimeError("weekly summary reached no admin")


async def run_weekly_summary(client):
    while True:
        try:
            now = datetime.now(TZ)
            config = await _safe(db.get_config()) or {}
            if is_due(now, config.get(STATE_KEY)):
                key = week_key(now)
                if await _claim_week(key):  # claim BEFORE sending: never double-send
                    end = monday_send_time(now)
                    try:
                        await send_summary(client, end - timedelta(days=7), end)
                    except Exception:
                        try:
                            await _release_week(key, config)
                        except Exception as error:
                            logger.error("weekly summary %s will not be retried: %s", key, type(error).__name__)
                        raise
            delay = min(seconds_until_next_send(datetime.now(TZ)), 3600)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("weekly summary loop error: %s", type(exc).__name__, exc_info=True)
            delay = 300
        await asyncio.sleep(max(delay, 1))


@Client.on_message(filters.command("weekly") & filters.private & filters.user(ADMIN_ID))
async def weekly_command(client, message):
    if message.from_user is None or message.from_user.id not in ADMIN_ID:
        return
    now = datetime.now(TZ)
    text = _with_note(await build_summary(now - timedelta(days=7), now, advance_search_snapshot=False))
    await message.reply_text(text, parse_mode=ParseMode.HTML)
