"""Bot side of the Zev Movies mini app: send jobs and the menu button.

webapp/server.py writes one job per Send tap to the ops collection
``webapp_send_jobs``: ``{_id, user_id, file_ids, created_at, state: "queued",
attempts: 0}``. run_webapp_worker claims queued jobs atomically (state
"working", attempts + 1, a lease token and expiry), runs the force-join gate
once for the whole batch and sends each file through the normal delivery path
(caption, link buttons, delete warning that turns into GET FILE).

A job has no Telegram event, so a missing join is handled here: the job moves
to "waiting_join", the usual join prompt goes to the user's DM and the
waiting-file record holds ``webapp_<job id>`` (the ``sendall_`` pattern). The
join-request handler or the prompt's Try Again then calls
req_fsub._deliver_file, which hands that id to deliver_waiting_job below.

Never double-send: a job is claimed by one worker (lease token on every
write), and each file id is added to ``sent_ids`` atomically before it is
sent, so a requeued job skips files already sent. A job stuck in "working"
past its lease is requeued once, then marked failed.

run_menu_button_sync points the default menu button ("🎬 Movies") at
bot_config.webapp_url, rechecking every 60 s and calling Telegram only when
the URL (or webapp_enabled) changes. It resets the button only after it set
one itself, so a BotFather-configured button survives a start without a URL.
It also stores the bot's @username in bot_config.bot_username once per start
(written only when it changed) for the mini app's "open the bot" link.
"""

import asyncio
import logging
import re
import secrets
import time
from urllib.parse import urlsplit

from bson import ObjectId
from pymongo import ReturnDocument
from pyrogram import raw
from pyrogram.enums import ParseMode
from pyrogram.types import MenuButtonDefault, MenuButtonWebApp, WebAppInfo

from database.db import db
from plugins import req_fsub
from plugins.access_policy import authorize_user_action
from plugins.task_supervisor import TaskConflict, supervisor
from plugins.workload import WorkloadRejected, delivery_guard, interactive_slot
from verification import VerificationStatus, verification_unavailable_message

logger = logging.getLogger(__name__)

JOBS_COLLECTION = "webapp_send_jobs"
WAITING_PREFIX = "webapp_"
POLL_SECONDS = 2
REQUEUE_CHECK_SECONDS = 30
LEASE_SECONDS = 600
MAX_ATTEMPTS = 2  # first claim + one requeue
MAX_CONCURRENT_JOBS = 4
MAX_FILES = 10
GAP_SECONDS = 1.0
MENU_CHECK_SECONDS = 60
MENU_BUTTON_TEXT = "🎬 Movies"


def _jobs():
    ops = getattr(db, "main_db", None)
    return None if ops is None else ops[JOBS_COLLECTION]


def waiting_key(job_id) -> str:
    return f"{WAITING_PREFIX}{job_id}"


def _job_id_filter(text: str):
    """Match the id whether the API stored an ObjectId or a string."""
    return {"$in": [text, ObjectId(text)]} if ObjectId.is_valid(text) else text


_HOST_RE = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z")
_URL_BAD_CHARS = re.compile(r"[\s\"'<>\\`{}|^]")


def webapp_url(config: dict) -> str | None:
    """The mini app URL when enabled and valid, else None.

    Valid = https, a plain DNS host name (no user info, no port, no IP), ASCII
    without spaces or quoting characters. Anything else is treated as unset.
    """
    if not (config or {}).get("webapp_enabled", True):
        return None
    url = str((config or {}).get("webapp_url") or "").strip()
    if not url or len(url) > 512 or not url.isascii() or _URL_BAD_CHARS.search(url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.scheme != "https" or parts.netloc.lower() != host or not _HOST_RE.match(host):
        return None
    return url


# ── Job store ────────────────────────────────────────────────────────────────
async def claim_job(jobs, now: float | None = None):
    now = time.time() if now is None else now
    return await jobs.find_one_and_update(
        {"state": "queued"},
        {
            "$set": {
                "state": "working",
                "lease_token": secrets.token_hex(8),
                "lease_until": now + LEASE_SECONDS,
            },
            "$inc": {"attempts": 1},
        },
        sort=[("created_at", 1)],
        return_document=ReturnDocument.AFTER,
    )


async def requeue_stale(jobs, now: float | None = None) -> list:
    """Jobs past their lease go back to the queue once, then fail.

    Returns the jobs that failed now: their users were told "sent"."""
    now = time.time() if now is None else now
    stale = {"state": "working", "lease_until": {"$lt": now}}
    failed = []
    while job := await jobs.find_one_and_update(
        {**stale, "attempts": {"$gte": MAX_ATTEMPTS}},
        {"$set": {"state": "failed", "error": "lease_expired", "finished_at": now}},
        return_document=ReturnDocument.AFTER,
    ):
        failed.append(job)
    await jobs.update_many(
        {**stale, "attempts": {"$lt": MAX_ATTEMPTS}},
        {"$set": {"state": "queued"}, "$unset": {"lease_token": "", "lease_until": ""}},
    )
    return failed


async def _set_state(jobs, job, state: str, error: str | None = None) -> bool:
    update = {"$set": {"state": state, "error": error}, "$unset": {"lease_until": ""}}
    if state in ("done", "failed"):
        update["$set"]["finished_at"] = time.time()
    result = await jobs.update_one({"_id": job["_id"], "lease_token": job["lease_token"]}, update)
    return bool(getattr(result, "modified_count", 0))


async def _notify(client, chat_id, text: str, **kwargs):
    try:
        return await client.send_message(chat_id, text, **kwargs)
    except Exception as exc:
        logger.warning("webapp_notify_failed error_type=%s", type(exc).__name__)
        return None


# ── Delivery ─────────────────────────────────────────────────────────────────
async def _deliver_batch(client, jobs, job, config: dict) -> None:
    """Send each file >= GAP_SECONDS apart; stop on the first failure."""
    from plugins.filter import _send_cached_file

    user_id = int(job["user_id"])
    file_ids = [str(file_id) for file_id in (job.get("file_ids") or [])][:MAX_FILES]
    try:
        # One delivery-rate token for the batch, like Send all.
        async with delivery_guard(user_id, f"webapp:{job['_id']}"):
            pass
    except WorkloadRejected as exc:
        await _notify(client, user_id, exc.public_message)
        await _set_state(jobs, job, "failed", "rate_limited")
        return
    sent = 0
    for file_id in file_ids:
        before = await jobs.find_one_and_update(
            {"_id": job["_id"], "lease_token": job["lease_token"]},
            {"$addToSet": {"sent_ids": file_id}, "$set": {"lease_until": time.time() + LEASE_SECONDS}},
            return_document=ReturnDocument.BEFORE,
        )
        if before is None:
            logger.warning("webapp_job_lease_lost job=%s", job["_id"])
            return
        if file_id in (before.get("sent_ids") or []):
            continue  # sent by an earlier attempt
        if sent:
            await asyncio.sleep(GAP_SECONDS)
        # The id is already in sent_ids, so an exception here must not leave the
        # job "working": a requeue would skip this file and end "done".
        file_data, error = None, "file_missing"
        try:
            file_data = await db.get_file(file_id)
            ok = bool(file_data) and await _send_cached_file(
                client,
                chat_id=user_id,
                user_id=user_id,
                file_obj_id=file_id,
                file_data=file_data,
                config=config,
                route="webapp_send",
            )
            if file_data:
                error = "send_failed"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # FloodWait, user blocked the bot, DB error...
            logger.warning("webapp_send_failed job=%s error_type=%s", job["_id"], type(exc).__name__)
            ok, error = False, f"send_error:{type(exc).__name__}"
        if not ok:
            # A file that cannot be read during a database outage is not gone.
            down = error == "file_missing" and getattr(db, "unavailable_shards", list)()
            reason = "A file is not reachable right now. " if down else (
                "A file is no longer available. " if error == "file_missing" else "")
            await _notify(
                client,
                user_id,
                f"⚠️ {reason}Stopped after {sent} of {len(file_ids)} files — tap Send again.",
            )
            await _set_state(jobs, job, "failed", error)
            return
        sent += 1
    await _set_state(jobs, job, "done")


async def _authorized_config(client, jobs, job):
    """The live config when the user may receive files, else None (job failed)."""
    user_id = int(job["user_id"])
    access = await authorize_user_action(user_id, "file_delivery")
    if access.allowed:
        return access.config
    if access.reason != "banned" and access.message:
        await _notify(client, user_id, access.message)
    await _set_state(jobs, job, "failed", access.reason or "denied")
    return None


async def process_job(client, job) -> None:
    """Gate once for the batch, then deliver (or park it behind a join prompt)."""
    jobs = _jobs()
    user_id = int(job["user_id"])
    config = await _authorized_config(client, jobs, job)
    if config is None:
        return
    async with interactive_slot("verification"):
        evaluation = await req_fsub._collect_outstanding_gates(client, user_id)
    status, key = evaluation.result.status, waiting_key(job["_id"])
    if status is VerificationStatus.PASS:
        await req_fsub._persist_passed_gate_state(user_id, evaluation.passed_due_gates)
        await _deliver_batch(client, jobs, job, config)
        return
    # Park first, so a join that lands right after the prompt finds the job.
    if not await _set_state(jobs, job, "waiting_join"):
        return
    if status is VerificationStatus.INDETERMINATE:
        await _notify(
            client,
            user_id,
            verification_unavailable_message(evaluation.result),
            reply_markup=req_fsub._retry_markup(key),
        )
        return
    prompt = await _notify(
        client,
        user_id,
        req_fsub._gates_text(evaluation.missing),
        reply_markup=req_fsub._gates_markup(evaluation.missing, key),
        parse_mode=ParseMode.HTML,
    )
    if prompt is not None:
        await req_fsub._remember_waiting_file(user_id, key, prompt)


async def deliver_waiting_job(client, chat_id, user_id: int, job_id: str) -> None:
    """Called by req_fsub._deliver_file once the gate passed for ``webapp_<id>``."""
    jobs = _jobs()
    if jobs is None:
        return
    job_key = _job_id_filter(job_id)
    job = await jobs.find_one_and_update(
        {"_id": job_key, "user_id": int(user_id), "state": "waiting_join"},
        {
            "$set": {
                "state": "working",
                "lease_token": secrets.token_hex(8),
                "lease_until": time.time() + LEASE_SECONDS,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if job is None:
        if await jobs.find_one({"_id": job_key}) is None:
            await _notify(client, chat_id, "⌛ This request expired. Open 🎬 Movies and tap Send again.")
        return  # already being sent or done
    config = await _authorized_config(client, jobs, job)
    if config is not None:
        await _deliver_batch(client, jobs, job, config)


async def _run_job(client, job, slots: asyncio.Semaphore) -> None:
    try:
        await process_job(client, job)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Send errors are handled in _deliver_batch (job failed, user told).
        # Anything else happens before a file is marked sent: left "working",
        # the lease expiry requeues it once.
        logger.error("webapp_job_failed job=%s error_type=%s", job.get("_id"), type(exc).__name__)
    finally:
        slots.release()


async def run_webapp_worker(client) -> None:
    slots = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
    last_requeue = 0.0
    while True:
        try:
            jobs = _jobs()
            if jobs is None:
                await asyncio.sleep(POLL_SECONDS)
                continue
            if time.time() - last_requeue >= REQUEUE_CHECK_SECONDS:
                last_requeue = time.time()
                for job in await requeue_stale(jobs):
                    await _notify(
                        client,
                        int(job["user_id"]),
                        "⚠️ Your files were interrupted and may not all have arrived — tap Send again.",
                    )
            await slots.acquire()
            try:
                job = await claim_job(jobs)
            except BaseException:
                slots.release()
                raise
            if not job:
                slots.release()
                await asyncio.sleep(POLL_SECONDS)
                continue
            try:
                supervisor.spawn(_run_job(client, job, slots), key=f"webapp-job:{job['_id']}", owner="webapp")
            except TaskConflict:
                slots.release()  # shutting down; the lease requeues it
                await asyncio.sleep(POLL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("webapp_worker_error error_type=%s", type(exc).__name__)
            await asyncio.sleep(POLL_SECONDS)


# ── Menu button ──────────────────────────────────────────────────────────────
_UNSET = object()


async def read_webapp_config() -> dict:
    """Fresh read (the shared config cache can lag up to its TTL)."""
    col = getattr(db, "config_col", None)
    if col is None:
        return await db.get_config()
    return await col.find_one({"_id": "bot_config"}, {"webapp_url": 1, "webapp_enabled": 1}) or {}


async def sync_menu_button(client, last=_UNSET):
    """Set the default menu button when the URL changed; return the URL now set."""
    url = webapp_url(await read_webapp_config())
    if url == last:
        return last
    if url is None and last is _UNSET:
        return None  # never set by us: keep a button configured in BotFather
    button = MenuButtonWebApp(text=MENU_BUTTON_TEXT, web_app=WebAppInfo(url=url)) if url else MenuButtonDefault()
    # inputUserEmpty = the default button for all users (Kurigram's chat_id=None sends "me").
    await client.invoke(
        raw.functions.bots.SetBotMenuButton(user_id=raw.types.InputUserEmpty(), button=await button.write(client))
    )
    logger.info("webapp_menu_button %s", "set" if url else "reset")
    return url


_USERNAME_RE = re.compile(r"[A-Za-z0-9_]{5,32}")


async def remember_bot_username(client) -> bool:
    """Store the bot's @username in bot_config (only when it changed); True once known."""
    username = str(getattr(getattr(client, "me", None), "username", None) or "")
    col = getattr(db, "config_col", None)
    if col is None or not _USERNAME_RE.fullmatch(username):
        return False
    current = await col.find_one({"_id": "bot_config"}, {"bot_username": 1}) or {}
    if current.get("bot_username") != username:
        await col.update_one({"_id": "bot_config"}, {"$set": {"bot_username": username}})
    return True


async def run_menu_button_sync(client) -> None:
    last = _UNSET
    named = False
    while True:
        if not named:
            try:
                named = await remember_bot_username(client)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("webapp_bot_username_failed error_type=%s", type(exc).__name__)
        try:
            last = await sync_menu_button(client, last)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("webapp_menu_button_failed error_type=%s", type(exc).__name__)
        await asyncio.sleep(MENU_CHECK_SECONDS)
