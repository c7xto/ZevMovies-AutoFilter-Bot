"""Send the waiting file as soon as the user's chat join request arrives.

When a user presses a file and has not joined a request-to-join gate,
plugins/req_fsub.py shows the join prompt and stores the waiting file
(database/join_requests.py). Telegram then sends the bot a chat_join_request
for every request the user makes. This handler records it (only for channels
that are configured request-to-join gates), re-runs the normal gate check, in
which a recorded pending request counts as passed, and when nothing is left
it claims the waiting file atomically, deletes the join prompt and sends the
file. The bot never approves the request. "Try Again" stays as the fallback.

plugins/readiness.py does not gate join-request updates. A request that
arrives during bootstrap is recorded at once and delivered when ready.
"""

import asyncio
import logging
import time

from pyrogram import Client
from pyrogram.types import ChatJoinRequest

from database.db import db
from database.join_requests import join_requests
from plugins import readiness, req_fsub
from plugins.access_gates import channel_key, get_access_gates
from plugins.workload import interactive_slot
from verification import VerificationStatus

logger = logging.getLogger(__name__)
READY_WAIT_SECONDS = 120
_READY_POLL_SECONDS = 1


def _request_gate_channel(config: dict, chat) -> str | None:
    """channel_key of the request-to-join gate this chat is, else None."""
    keys = {channel_key(getattr(chat, "id", None))}
    if getattr(chat, "username", None):
        keys.add(channel_key(chat.username))
    keys.discard("")
    for gate in get_access_gates(config):
        if gate.get("join_request") and channel_key(gate.get("id")) in keys:
            return channel_key(gate["id"])
    return None


async def _group_request_channel(chat) -> str | None:
    """channel_key when a group uses this chat as its request-to-join channel."""
    try:
        if await asyncio.wait_for(db.is_group_request_channel(chat.id), timeout=2.0):
            return channel_key(chat.id)
    except Exception as exc:
        logger.warning("join_request_group_lookup_failed error_type=%s", type(exc).__name__)
    return None


async def _wait_until_ready(timeout: float = READY_WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    while not readiness.is_ready():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_READY_POLL_SECONDS)
    return True


async def _record_with_retry(user_id: int, channel: str) -> bool:
    """Write the join-request record, retrying once. Telegram sends no new
    update for a request that stays pending, so a lost write is logged as an
    ERROR; the user recovers through the Try Again prompt."""
    error = "store_unavailable"
    for _attempt in range(2):
        try:
            if await asyncio.wait_for(join_requests.record_request(user_id, channel), timeout=5.0):
                return True
            error = "store_unavailable"
        except Exception as exc:
            error = type(exc).__name__
    logger.error("join_request_record_failed channel=%s error_type=%s", channel, error)
    return False


async def deliver_waiting_file(client, user_id: int) -> bool:
    """Send the user's waiting file if every gate now passes. True if sent."""
    waiting = await join_requests.get_waiting(user_id)
    if not waiting:
        return False
    async with interactive_slot("verification_join_request"):
        evaluation = await req_fsub._collect_outstanding_gates(
            client, user_id, req_fsub.split_group_token(waiting["file_obj_id"])[1]
        )
    if evaluation.result.status is not VerificationStatus.PASS:
        return False  # other channels still missing; the prompt stays
    claimed = await join_requests.claim_waiting(
        user_id, waiting["file_obj_id"], waiting["prompt_message_id"]
    )
    if not claimed:
        return False  # a duplicate update or "Try Again" already sent it
    await req_fsub._persist_passed_gate_state(user_id, evaluation.passed_due_gates)
    try:
        await client.delete_messages(claimed["prompt_chat_id"], claimed["prompt_message_id"])
    except Exception:
        pass
    await req_fsub._deliver_file(client, claimed["chat_id"], user_id, claimed["file_obj_id"])
    return True


@Client.on_chat_join_request()
async def on_chat_join_request(client: Client, request: ChatJoinRequest):
    user = getattr(request, "from_user", None)
    if not user:
        return
    try:
        config = await asyncio.wait_for(db.get_config(), timeout=2.0)
    except Exception as exc:
        logger.warning("join_request_config_unavailable error_type=%s", type(exc).__name__)
        return
    channel = _request_gate_channel(config, request.chat) or await _group_request_channel(request.chat)
    if channel is None:
        return  # not a configured request-to-join gate
    if not await _record_with_retry(user.id, channel):
        return
    if not await _wait_until_ready():
        return  # recorded; "Try Again" or the next press will pass the gate
    try:
        await deliver_waiting_file(client, user.id)
    except Exception as exc:
        logger.warning("join_request_delivery_failed error_type=%s", type(exc).__name__)
