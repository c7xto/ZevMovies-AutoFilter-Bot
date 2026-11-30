"""
req_fsub.py — Request-FSub and Two-Stage Verification config/admin support,
plus the unified Verification Gates entry point that enforces both of them
(alongside Main FSub) before a file is delivered.

  Request-FSub:
    - Unlimited channels in a pool (bot_config.req_fsub_channels)
    - Timer per user (req_fsub_interval_hours) — not re-checked on every tap

  Two-Stage Verification:
    - Exactly 2 fixed channels (bot_config.two_stage_channels), only active
      once both slots are set
    - Fixed 30-minute per-user re-verification window (TWO_STAGE_VERIFY_INTERVAL
      in db.py) — not admin-tunable like req_fsub's interval

  Both gates, and Main FSub, are enforced through ONE path —
  check_verification_gates() at the bottom of this file — built on the same
  real join-link (_get_link) and real membership-check
  (check_channel_membership) primitives, so a file is never delivered
  without Telegram actually confirming membership. When more than one gate
  is outstanding for a user, they see a single combined "join these N
  channels, then Continue" screen instead of separate sequential prompts —
  this replaced an earlier design where each gate had its own standalone
  check-and-show flow and users could face up to 3 sequential join prompts
  for one file.
"""

import logging
import asyncio
import re
import time

from pyrogram.errors import InviteHashEmpty, InviteHashExpired, InviteHashInvalid
from collections import OrderedDict
from dataclasses import dataclass
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardButton, CallbackQuery, Message
from plugins.mobile_ui import MobileInlineKeyboardMarkup as InlineKeyboardMarkup
from pyrogram.enums import ParseMode
from database.db import db
from database.join_requests import join_requests
from plugins import ui_text
from plugins.access_policy import authorize_user_action, enforce_user_action
from plugins.callbacks import answer_callback_safely
from plugins.workload import interactive_slot, record_workload_metric
from plugins.access_gates import GRACE_SECONDS, channel_key, get_access_gates, group_gate
from plugins.group_settings import forget_group_options, get_group_options
from verification import (
    VerificationResult,
    VerificationStatus,
    check_channel_membership,
    verification_unavailable_message,
)

logger = logging.getLogger(__name__)
_memory_gate_cache = OrderedDict()
_MEMORY_GATE_CACHE_MAX = 10_000
_VERIFICATION_IO_TIMEOUT = 2.0
SEND_ALL_PREFIX = "sendall_"
WEBAPP_JOB_PREFIX = "webapp_"  # plugins/webapp_jobs.py WAITING_PREFIX
_GROUP_TOKEN = re.compile(r"([0-9a-fA-F]{24})_g(-?\d+)")


def group_token(file_obj_id: str, group_id=None) -> str:
    """The file a join prompt waits for, plus the group whose search it came from."""
    return f"{file_obj_id}_g{int(group_id)}" if group_id is not None else file_obj_id


def split_group_token(token: str) -> tuple[str, int | None]:
    match = _GROUP_TOKEN.fullmatch(str(token))
    return (match[1], int(match[2])) if match else (token, None)


@dataclass(frozen=True)
class GateEvaluation:
    result: VerificationResult
    missing: tuple[dict, ...] = ()
    passed_due_gates: frozenset[str] = frozenset()


def _gate_evaluation(result, missing=(), passed_due_gates=()):
    return GateEvaluation(result, tuple(missing), frozenset(passed_due_gates))


async def _persist_passed_gate_state(user_id: int, passed_due_gates):
    writes = []
    if "request_fsub" in passed_due_gates:
        writes.append(db.mark_req_fsub_verified(user_id))
    if "two_stage" in passed_due_gates:
        writes.append(db.mark_two_stage_verified(user_id))
    if not writes:
        return
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*writes, return_exceptions=True),
            timeout=_VERIFICATION_IO_TIMEOUT,
        )
        if any(result is False or isinstance(result, BaseException) for result in results):
            logger.warning("Legacy verification cache persistence was incomplete")
    except TimeoutError:
        logger.warning("Legacy verification cache persistence timed out")


async def _invite_link_is_dead(client, ch_str, link, require_join_request=False) -> bool:
    """True only when Telegram confirms the link is revoked, expired or full,
    or (for request-to-join gates) confirms it is a direct-join link."""
    if not ch_str.lstrip("-").isdigit():
        return False
    try:
        info = await asyncio.wait_for(
            client.get_chat_invite_link(int(ch_str), link),
            timeout=_VERIFICATION_IO_TIMEOUT,
        )
    except (InviteHashExpired, InviteHashInvalid, InviteHashEmpty):
        return True  # definitive: Telegram says this link no longer exists
    except Exception:
        return False  # network/unknown errors keep the stored link
    if getattr(info, "is_revoked", False):
        return True
    if require_join_request and getattr(info, "creates_join_request", None) is False:
        return True
    expire = getattr(info, "expire_date", None)
    if expire is not None and expire.timestamp() <= time.time():
        return True
    limit = getattr(info, "member_limit", None)
    return bool(limit) and (getattr(info, "member_count", 0) or 0) >= limit


async def _get_link(client, entry) -> str | None:
    channel_id = entry.get("id") if isinstance(entry, dict) else entry
    stored_link = entry.get("link") if isinstance(entry, dict) else None
    join_request = bool(entry.get("join_request")) if isinstance(entry, dict) else False
    if not channel_id:
        return None

    ch_str = str(channel_id).strip()

    # Private invite link stored as https://t.me/+xxxx — reuse unless Telegram
    # says it is dead; a failed check keeps the stored link (no fail-closed).
    if stored_link and stored_link.startswith("https://t.me/+"):
        if not await _invite_link_is_dead(client, ch_str, stored_link, join_request):
            return stored_link
    # Any other stored https link — use as-is
    elif stored_link and stored_link.startswith("https://"):
        return stored_link

    # Public @username
    if ch_str.startswith("@"):
        return f"https://t.me/{ch_str.lstrip('@')}"

    # Try to resolve public username via API
    try:
        ch = int(ch_str) if ch_str.lstrip("-").isdigit() else ch_str
        chat = await client.get_chat(ch)
        uname = getattr(chat, "username", None)
        if uname:
            return f"https://t.me/{uname}"
    except Exception:
        pass

    # Private channel — generate an invite link. Request-to-join gates get a
    # request link (the pending request itself passes the gate, see
    # plugins/join_request.py); other gates get a direct join link, because a
    # request cannot satisfy a required membership gate until approved.
    if ch_str.lstrip("-").isdigit():
        try:
            link = await asyncio.wait_for(
                client.create_chat_invite_link(int(ch_str), creates_join_request=join_request),
                timeout=_VERIFICATION_IO_TIMEOUT,
            )
            source = entry.get("source") if isinstance(entry, dict) else None
            gate_key = entry.get("key") if isinstance(entry, dict) else None
            try:
                if source == "main_fsub":
                    update = db.update_fsub_channel_link(channel_id, link.invite_link)
                elif source == "two_stage":
                    update = db.update_two_stage_channel_link(channel_id, link.invite_link)
                elif source == "request_fsub":
                    update = db.update_req_fsub_link(channel_id, link.invite_link)
                elif source == "group_gate":
                    update = db.update_group(
                        entry["group_id"], {"settings.gate_channel.link": link.invite_link}
                    )
                    forget_group_options(entry["group_id"])
                elif gate_key:
                    update = db.update_access_gate_link(gate_key, link.invite_link)
                else:
                    update = None
                if update is not None:
                    await asyncio.wait_for(update, timeout=_VERIFICATION_IO_TIMEOUT)
            except Exception as exc:
                logger.warning(
                    "Could not persist generated access-gate link error_type=%s",
                    type(exc).__name__,
                )
            return link.invite_link
        except Exception as e:
            logger.debug(f"req_fsub: no invite link for {channel_id}: {e}")
            return None

    return f"https://t.me/{ch_str}"


async def _deliver_file(client, chat_id, user_id: int, file_obj_id: str):
    """Fetches and sends a cached file by its Mongo ObjectId string, with
    the standard expired-file fallback and auto-delete scheduling. Called
    from vgate_check_callback once every outstanding gate has passed.

    ``sendall_<session>`` (from Send all) sends that whole season batch;
    ``webapp_<job>`` (mini app Send) sends that job's files."""
    file_obj_id = split_group_token(file_obj_id)[0]
    if file_obj_id.startswith(WEBAPP_JOB_PREFIX):
        from plugins.webapp_jobs import deliver_waiting_job

        await deliver_waiting_job(client, chat_id, user_id, file_obj_id[len(WEBAPP_JOB_PREFIX) :])
        return
    if file_obj_id.startswith(SEND_ALL_PREFIX):
        access = await authorize_user_action(user_id, "file_delivery")
        if not access.allowed:
            await client.send_message(chat_id, access.message or "Action denied.")
            return
        from plugins.filter import start_episode_batch

        await start_episode_batch(
            client, chat_id, user_id, file_obj_id[len(SEND_ALL_PREFIX) :], access.config
        )
        return
    file_data = await db.get_file(file_obj_id)
    if not file_data:
        await client.send_message(
            chat_id, "✅ Verified! But the file is no longer available. Please search again."
        )
        return

    access = await authorize_user_action(user_id, "file_delivery")
    if not access.allowed:
        await client.send_message(chat_id, access.message or "Action denied.")
        return
    cfg = access.config
    from plugins.filter import deliver_cached_file

    await deliver_cached_file(
        client,
        chat_id=chat_id,
        user_id=user_id,
        file_obj_id=file_obj_id,
        file_data=file_data,
        config=cfg,
        route="file_delivery_verification",
    )


# ── VERIFICATION GATES ───────────────────────────────────────────────────────
# See module docstring. This is the entry point filter.py and start.py call
# before delivering a file — Main FSub, Request-FSub, and Two-Stage are all
# evaluated here and combined into one join screen when more than one is
# outstanding, reusing _get_link/check_channel_membership/_deliver_file above.


async def _channel_display_name(client, channel_id) -> str:
    try:
        ch = int(str(channel_id)) if str(channel_id).lstrip("-").isdigit() else str(channel_id)
        chat = await asyncio.wait_for(client.get_chat(ch), timeout=_VERIFICATION_IO_TIMEOUT)
        title = str(getattr(chat, "title", None) or "this channel").strip()
        return title[:48] or "this channel"
    except Exception:
        return "this channel"


async def _pending_request_channels(user_id: int, gates) -> set[str]:
    """Channels of request-mode gates the user has a recorded join request for."""
    channels = [channel_key(gate["id"]) for gate in gates if gate.get("join_request")]
    if not channels:
        return set()
    try:
        return await asyncio.wait_for(
            join_requests.pending_channels(user_id, channels),
            timeout=_VERIFICATION_IO_TIMEOUT,
        )
    except Exception as exc:
        record_workload_metric("join_request_read_failure")
        logger.warning("join_request_read_failed error_type=%s", type(exc).__name__)
        return set()


async def _collect_outstanding_gates(client, user_id: int, group_id=None):
    """Evaluate canonical gates with bounded cache reads and a grace window.

    ``group_id`` is the group whose search result is being delivered: that
    group's own join channel is required too, for this delivery only."""
    try:
        config = await asyncio.wait_for(db.get_config(), timeout=2.0)
    except Exception as exc:
        logger.warning(
            "verification_indeterminate gate=config error_type=%s",
            type(exc).__name__,
        )
        return _gate_evaluation(VerificationResult.indeterminate("config_unavailable"))

    gates = get_access_gates(config)
    if group_id is not None:
        try:
            options = await asyncio.wait_for(get_group_options(group_id), timeout=2.0)
        except Exception as exc:
            logger.warning(
                "verification_indeterminate gate=group_gate error_type=%s",
                type(exc).__name__,
            )
            return _gate_evaluation(VerificationResult.indeterminate("group_gate_unavailable"))
        extra = group_gate(group_id, options["gate_channel"])
        known = {channel_key(gate.get("id")) for gate in gates}
        if extra and channel_key(extra["id"]) not in known:
            gates = [*gates, extra]
    if not gates:
        return _gate_evaluation(VerificationResult.allow("no_access_gates"))
    if any(not gate.get("id") for gate in gates):
        return _gate_evaluation(VerificationResult.indeterminate("missing_access_gate_channel_id"))

    now = time.time()
    keys = [gate["key"] for gate in gates]
    persistent_cache = {}
    if hasattr(db, "get_verification_cache"):
        try:
            persistent_cache = await asyncio.wait_for(
                db.get_verification_cache(user_id, keys), timeout=2.0
            )
        except Exception as exc:
            record_workload_metric("verification_cache_read_failure")
            logger.warning(
                "verification_cache_unavailable error_type=%s",
                type(exc).__name__,
            )

    cache = {}
    for gate in gates:
        cache_key = (id(db), int(user_id), gate["key"])
        record = persistent_cache.get(gate["key"]) or _memory_gate_cache.get(cache_key)
        if record:
            cache[gate["key"]] = record
            _memory_gate_cache[cache_key] = record
            _memory_gate_cache.move_to_end(cache_key)
    while len(_memory_gate_cache) > _MEMORY_GATE_CACHE_MAX:
        _memory_gate_cache.popitem(last=False)

    def _timestamp(value):
        if hasattr(value, "timestamp"):
            return value.timestamp()
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    legacy_status = {}
    sources = {gate.get("source") for gate in gates}
    legacy_readers = {}
    if "request_fsub" in sources and hasattr(db, "get_req_fsub_gate_status"):
        legacy_readers["request_fsub"] = db.get_req_fsub_gate_status(user_id)
    if "two_stage" in sources and hasattr(db, "get_two_stage_gate_status"):
        legacy_readers["two_stage"] = db.get_two_stage_gate_status(user_id)
    if legacy_readers:
        try:
            values = await asyncio.wait_for(
                asyncio.gather(*legacy_readers.values(), return_exceptions=True),
                timeout=_VERIFICATION_IO_TIMEOUT,
            )
            for source, value in zip(legacy_readers, values):
                if isinstance(value, VerificationResult):
                    legacy_status[source] = value
                elif isinstance(value, BaseException):
                    record_workload_metric("verification_legacy_cache_read_failure")
        except TimeoutError:
            record_workload_metric("verification_legacy_cache_read_timeout")

    due = []
    for gate in gates:
        record = cache.get(gate["key"], {})
        if _timestamp(record.get("valid_until")) > now:
            continue
        old_status = legacy_status.get(gate.get("source"))
        if old_status and old_status.status is VerificationStatus.PASS:
            continue
        due.append(gate)
    if not due:
        return _gate_evaluation(VerificationResult.allow("verification_cache_valid"))

    pending_requests = await _pending_request_channels(user_id, due)
    try:
        membership_results = await asyncio.wait_for(
            asyncio.gather(
                *[
                    check_channel_membership(
                        client,
                        gate["id"],
                        user_id,
                        allow_pending_request=False,
                    )
                    for gate in due
                ],
                return_exceptions=True,
            ),
            timeout=_VERIFICATION_IO_TIMEOUT,
        )
    except TimeoutError:
        if all(
            _timestamp(cache.get(gate["key"], {}).get("grace_until")) > now
            for gate in due
        ):
            record_workload_metric("verification_grace_pass")
            logger.warning("verification_grace_pass reason=telegram_membership_timeout")
            return _gate_evaluation(VerificationResult.allow("verification_timeout_grace"))
        return _gate_evaluation(VerificationResult.indeterminate("telegram_membership_timeout"))
    missing, passed_due_gates = [], set()
    for gate, result in zip(due, membership_results):
        if isinstance(result, BaseException):
            result = VerificationResult.indeterminate("access_gate_task_error")
        if (
            result.status is VerificationStatus.DENY
            and gate.get("join_request")
            and channel_key(gate["id"]) in pending_requests
        ):
            # Telegram reports a pending requester as "not a member"; our own
            # record of their chat_join_request is what passes this gate.
            result = VerificationResult.allow("pending_join_request")
        record = cache.get(gate["key"], {})
        if result.status is VerificationStatus.INDETERMINATE:
            if _timestamp(record.get("grace_until")) > now:
                record_workload_metric("verification_grace_pass")
                logger.warning(
                    "verification_grace_pass gate_key=%s reason=%s",
                    gate["key"],
                    result.reason,
                )
                continue
            return _gate_evaluation(result)
        if result.status is VerificationStatus.DENY:
            _memory_gate_cache.pop((id(db), int(user_id), gate["key"]), None)
            try:
                await asyncio.wait_for(
                    db.invalidate_gate_verification(user_id, gate["key"]), timeout=2.0
                )
            except Exception:
                record_workload_metric("verification_cache_invalidation_failure")
            link = await _get_link(client, gate)
            if not link:
                return _gate_evaluation(
                    VerificationResult.indeterminate("access_gate_link_unavailable")
                )
            name = await _channel_display_name(client, gate["id"])
            missing.append(
                {"label": name, "link": link, "join_request": bool(gate.get("join_request"))}
            )
            continue

        interval = int(gate.get("interval_seconds", 900))
        valid_until = now + interval
        grace_until = valid_until + GRACE_SECONDS
        memory_record = {"valid_until": valid_until, "grace_until": grace_until}
        cache_key = (id(db), int(user_id), gate["key"])
        _memory_gate_cache[cache_key] = memory_record
        try:
            persisted = await asyncio.wait_for(
                db.mark_gate_verified(user_id, gate["key"], interval, GRACE_SECONDS),
                timeout=2.0,
            )
            if persisted:
                _memory_gate_cache[cache_key] = persisted
        except Exception:
            record_workload_metric("verification_cache_write_failure")
        passed_due_gates.add(str(gate.get("source") or "access_gates"))

    if missing:
        return _gate_evaluation(
            VerificationResult.deny("verification_channels_missing"),
            missing,
            passed_due_gates,
        )
    return _gate_evaluation(
        VerificationResult.allow("all_gates_passed"),
        passed_due_gates=passed_due_gates,
    )


def _wants_join_request(missing) -> bool:
    return any(m.get("join_request") for m in missing)


def _gates_text(missing, still: bool = False) -> str:
    if _wants_join_request(missing):
        if still:
            # A recorded request passes its gate, so none exists here; a
            # still-pending Telegram request sends no new update until the
            # user cancels it and requests again.
            return ui_text.join_request_not_found_text()
        if all(m.get("join_request") and m.get("link") for m in missing):
            return ui_text.force_join_text()  # the file follows automatically
        return ui_text.join_then_try_again_text()
    return ui_text.join_channels_text(len(missing), still)


def _gates_markup(missing: list, file_obj_id: str) -> InlineKeyboardMarkup:
    if _wants_join_request(missing):
        # Reference-bot layout: one request button per channel, the file
        # follows automatically; "Try Again" is the manual fallback.
        buttons = [
            [
                InlineKeyboardButton(
                    ui_text.BTN_REQUEST_JOIN if m.get("join_request") else f"📢 Join {m['label']}",
                    url=m["link"],
                )
            ]
            for m in missing
        ]
        buttons.append(
            [InlineKeyboardButton(ui_text.BTN_TRY_AGAIN, callback_data=f"vgate_check#{file_obj_id}")]
        )
        return InlineKeyboardMarkup(buttons)
    buttons = [[InlineKeyboardButton(f"📢 Join {m['label']}", url=m["link"])] for m in missing]
    buttons.append(
        [
            InlineKeyboardButton(
                "✅ I've Joined Everything — Continue",
                callback_data=f"vgate_check#{file_obj_id}",
            )
        ]
    )
    buttons.append([InlineKeyboardButton("‹ Back to Results", callback_data="vgate_back")])
    return InlineKeyboardMarkup(buttons)


def _retry_markup(file_obj_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔄 Retry Verification", callback_data=f"vgate_check#{file_obj_id}")],
            [InlineKeyboardButton("‹ Back to Results", callback_data="vgate_back")],
        ]
    )


async def check_verification_gates(client, event, file_obj_id: str, group_id=None) -> bool:
    """Entry point called right before a file would be delivered.

    ``group_id`` (a group search result opened in PM) adds that group's own
    join channel; it travels with the file in the prompt's buttons and the
    waiting-file record, so every later re-check requires it as well.

    Returns True  → deliver the file now (nothing outstanding).
    Returns False → the combined join screen was shown; delivery happens
                     later, from vgate_check_callback, once every
                     outstanding gate is genuinely re-verified.
    """
    if not (await enforce_user_action(event, "verification")).allowed:
        return False
    user = getattr(event, "from_user", None)
    if not user:
        return True

    async with interactive_slot("verification"):
        evaluation = await _collect_outstanding_gates(client, user.id, group_id)
    file_obj_id = group_token(file_obj_id, group_id)
    gate_result, missing = evaluation.result, evaluation.missing
    if gate_result.status is VerificationStatus.INDETERMINATE:
        message = verification_unavailable_message(gate_result)
        if isinstance(event, CallbackQuery):
            await event.message.reply_text(message, reply_markup=_retry_markup(file_obj_id))
        else:
            await event.reply_text(message, reply_parameters=None)
        return False
    if gate_result.status is VerificationStatus.PASS:
        await _persist_passed_gate_state(user.id, evaluation.passed_due_gates)
        return True

    text = _gates_text(missing)
    markup = _gates_markup(missing, file_obj_id)

    if isinstance(event, CallbackQuery):
        # Keep the results visible behind this actionable verification card.
        prompt = await event.message.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    else:
        prompt = await event.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    await _remember_waiting_file(user.id, file_obj_id, prompt)

    return False


async def _remember_waiting_file(user_id: int, file_obj_id: str, prompt) -> None:
    """Persist the file this join prompt is waiting for (latest press wins),
    so plugins/join_request.py can send it when the join request arrives."""
    chat_id = getattr(getattr(prompt, "chat", None), "id", None)
    message_id = getattr(prompt, "id", None)
    if chat_id is None or message_id is None:
        return
    try:
        await asyncio.wait_for(
            join_requests.save_waiting(user_id, file_obj_id, chat_id, chat_id, message_id),
            timeout=_VERIFICATION_IO_TIMEOUT,
        )
    except Exception as exc:
        record_workload_metric("waiting_file_write_failure")
        logger.warning("waiting_file_write_failed error_type=%s", type(exc).__name__)


async def _claim_for_delivery(user_id: int, file_obj_id: str, prompt_message_id: int) -> bool:
    """False only when this prompt's file was already sent (e.g. by the join
    request handler); a missing record or store error keeps today's delivery."""
    try:
        if await asyncio.wait_for(
            join_requests.claim_waiting(user_id, file_obj_id, prompt_message_id),
            timeout=_VERIFICATION_IO_TIMEOUT,
        ):
            return True
        return not await asyncio.wait_for(
            join_requests.was_sent(user_id, file_obj_id, prompt_message_id),
            timeout=_VERIFICATION_IO_TIMEOUT,
        )
    except Exception as exc:
        logger.warning("waiting_file_claim_failed error_type=%s", type(exc).__name__)
        return True


@Client.on_callback_query(filters.regex(r"^vgate_check#"))
async def vgate_check_callback(client: Client, callback: CallbackQuery):
    # The readiness gate leaves this unanswered: the toast is the first awaitable.
    await answer_callback_safely(callback, ui_text.TOAST_CHECKING)
    if not (await enforce_user_action(callback, "verification")).allowed:
        return
    file_obj_id = callback.data.split("#", 1)[1]
    user_id = callback.from_user.id

    async with interactive_slot("verification_callback"):
        evaluation = await _collect_outstanding_gates(
            client, user_id, split_group_token(file_obj_id)[1]
        )
    gate_result, missing = evaluation.result, evaluation.missing
    if gate_result.status is VerificationStatus.INDETERMINATE:
        try:
            await callback.message.edit_text(
                verification_unavailable_message(gate_result),
                reply_markup=_retry_markup(file_obj_id),
            )
        except Exception:
            pass
        return
    if gate_result.status is VerificationStatus.DENY:
        try:
            await callback.message.edit_text(
                _gates_text(missing, still=True),
                reply_markup=_gates_markup(missing, file_obj_id),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
        await _remember_waiting_file(user_id, file_obj_id, callback.message)
        return

    await _persist_passed_gate_state(user_id, evaluation.passed_due_gates)
    deliver = await _claim_for_delivery(user_id, file_obj_id, callback.message.id)

    try:
        await callback.message.delete()
    except Exception:
        pass
    if deliver:
        await _deliver_file(client, callback.message.chat.id, user_id, file_obj_id)


@Client.on_callback_query(filters.regex(r"^vgate_back$"))
async def vgate_back_callback(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback)
    try:
        await callback.message.delete()
    except Exception:
        pass
