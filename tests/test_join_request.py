"""Request-to-join force-join: link type, auto-send on chat_join_request,
multiple channels, unknown channels, duplicates, restart and Try Again."""

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from database.join_requests import JoinRequestStore
from plugins import join_request, readiness, req_fsub, ui_text
from plugins.access_gates import get_access_gates, legacy_access_gates
from verification import VerificationResult

ROOT = Path(__file__).resolve().parents[1]
USER = 7
PROMPT_ID = 55


# ── Tiny in-memory Mongo stand-in (no awaits inside, so each call is atomic) ──
def _match(doc, query):
    for key, expected in query.items():
        actual = doc.get(key)
        if isinstance(expected, dict):
            for op, arg in expected.items():
                if op == "$in" and actual not in arg:
                    return False
                if op == "$gt" and not (actual is not None and actual > arg):
                    return False
        elif actual != expected:
            return False
    return True


class _Cursor:
    def __init__(self, docs):
        self.docs = docs

    async def to_list(self, length=None):
        return self.docs[:length]


class FakeCollection:
    def __init__(self):
        self.docs, self.indexes = {}, []

    async def create_index(self, keys, **kwargs):
        self.indexes.append((keys, kwargs))

    async def update_one(self, flt, update, upsert=False):
        doc = self.docs.get(flt["_id"])
        if doc is None and upsert:
            doc = self.docs[flt["_id"]] = {"_id": flt["_id"]}
        if doc is not None:
            doc.update(update["$set"])
            for key in update.get("$unset", {}):
                doc.pop(key, None)

    async def replace_one(self, flt, document, upsert=False):
        self.docs[flt["_id"]] = {"_id": flt["_id"], **document}

    def find(self, query):
        return _Cursor([dict(d) for d in self.docs.values() if _match(d, query)])

    async def find_one(self, query):
        return next((dict(d) for d in self.docs.values() if _match(d, query)), None)

    async def find_one_and_update(self, query, update, return_document=None):
        for doc in self.docs.values():
            if _match(doc, query):
                doc.update(update["$set"])
                return dict(doc)
        return None


class FakeDatabase(dict):
    def __missing__(self, name):
        self[name] = FakeCollection()
        return self[name]


class GateDb:
    """The parts of database.db.db the gate path uses."""

    def __init__(self, channels):
        self.config = {
            "req_fsub_interval_hours": 24,
            "req_fsub_channels": [{"id": c, "link": "https://t.me/+req"} for c in channels],
        }
        self.verified, self.req_marked = {}, []

    async def get_config(self):
        return self.config

    async def get_verification_cache(self, _user_id, keys):
        return {k: v for k, v in self.verified.items() if k in keys}

    async def mark_gate_verified(self, _user_id, key, interval, grace=900):
        record = {"valid_until": time.time() + interval, "grace_until": time.time() + interval + grace}
        self.verified[key] = record
        return record

    async def invalidate_gate_verification(self, _user_id, key):
        self.verified.pop(key, None)

    async def get_req_fsub_gate_status(self, _user_id):
        return VerificationResult.deny("request_fsub_due")

    async def mark_req_fsub_verified(self, user_id):
        self.req_marked.append(user_id)

    async def update_req_fsub_link(self, *_args):
        return None


class FakeClient:
    def __init__(self):
        self.delete_messages = AsyncMock()

    async def get_chat(self, channel_id):
        return SimpleNamespace(title=f"Channel {channel_id}", username=None)

    async def get_chat_invite_link(self, _chat_id, _link):
        return SimpleNamespace(is_revoked=False, expire_date=None, member_limit=None, creates_join_request=True)


@pytest.fixture
def env(monkeypatch):
    req_fsub._memory_gate_cache.clear()
    database = FakeDatabase()
    store = JoinRequestStore(database)
    gate_db = GateDb([-1001, -1002])
    deliver = AsyncMock()
    monkeypatch.setattr(req_fsub, "db", gate_db)
    monkeypatch.setattr(join_request, "db", gate_db)
    monkeypatch.setattr(req_fsub, "join_requests", store)
    monkeypatch.setattr(join_request, "join_requests", store)
    monkeypatch.setattr(req_fsub, "_deliver_file", deliver)
    monkeypatch.setattr(req_fsub, "enforce_user_action", AsyncMock(return_value=SimpleNamespace(allowed=True)))
    monkeypatch.setattr(req_fsub, "answer_callback_safely", AsyncMock())
    # Telegram never reports a pending requester as a member.
    monkeypatch.setattr(req_fsub, "check_channel_membership", AsyncMock(return_value=VerificationResult.deny("not_a_member")))
    monkeypatch.setattr(readiness, "is_ready", lambda: True)
    yield SimpleNamespace(database=database, store=store, gate_db=gate_db, deliver=deliver, client=FakeClient(), monkeypatch=monkeypatch)
    req_fsub._memory_gate_cache.clear()


def _press_event():
    prompt = SimpleNamespace(id=PROMPT_ID, chat=SimpleNamespace(id=USER))
    return SimpleNamespace(from_user=SimpleNamespace(id=USER), reply_text=AsyncMock(return_value=prompt))


def _join(channel_id):
    return SimpleNamespace(from_user=SimpleNamespace(id=USER), chat=SimpleNamespace(id=channel_id, username=None))


def _callback():
    message = SimpleNamespace(id=PROMPT_ID, chat=SimpleNamespace(id=USER), delete=AsyncMock(), edit_text=AsyncMock())
    return SimpleNamespace(id="q", data="vgate_check#file1", from_user=SimpleNamespace(id=USER), message=message)


# ── Links and gate config ────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_request_gate_link_is_created_as_join_request(monkeypatch):
    monkeypatch.setattr(req_fsub, "db", SimpleNamespace(update_req_fsub_link=AsyncMock()))
    client = SimpleNamespace(
        get_chat=AsyncMock(return_value=SimpleNamespace(username=None)),
        create_chat_invite_link=AsyncMock(return_value=SimpleNamespace(invite_link="https://t.me/+new")),
    )
    gate = {"id": -1001, "source": "request_fsub", "join_request": True}
    assert await req_fsub._get_link(client, gate) == "https://t.me/+new"
    assert client.create_chat_invite_link.await_args.kwargs["creates_join_request"] is True
    await req_fsub._get_link(client, {"id": -1003, "source": "main_fsub"})
    assert client.create_chat_invite_link.await_args.kwargs["creates_join_request"] is False


@pytest.mark.asyncio
async def test_stored_direct_link_is_replaced_for_request_gates():
    direct = SimpleNamespace(
        get_chat_invite_link=AsyncMock(return_value=SimpleNamespace(is_revoked=False, expire_date=None, member_limit=None, creates_join_request=False))
    )
    assert await req_fsub._invite_link_is_dead(direct, "-1001", "https://t.me/+x", True) is True
    assert await req_fsub._invite_link_is_dead(direct, "-1001", "https://t.me/+x") is False


def test_only_timed_request_fsub_gates_use_join_requests():
    gates = legacy_access_gates({"fsub_channels": [-1003], "req_fsub_channels": [-1001, -1003]})
    by_id = {g["id"]: g for g in gates}
    assert by_id[-1001]["join_request"] is True
    assert not by_id[-1003].get("join_request")  # required wins over request mode
    canonical = get_access_gates({
        "access_gates_schema_version": 1,
        "access_gates": [
            {"id": -1, "mode": "required", "join_request": True},
            {"id": -2, "mode": "timed", "join_request": True},
            {"id": -3, "mode": "timed"},
        ],
    })
    assert [g["join_request"] for g in canonical] == [False, True, False]


def test_readiness_does_not_gate_join_requests():
    assert "on_chat_join_request" not in (ROOT / "plugins/readiness.py").read_text(encoding="utf-8")


# ── Auto-send flow ───────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_prompt_then_join_requests_send_file_once_and_delete_prompt(env):
    event = _press_event()
    assert await req_fsub.check_verification_gates(env.client, event, "file1") is False
    text = event.reply_text.await_args.args[0]
    rows = event.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert text == ui_text.force_join_text()
    assert [b.text for r in rows for b in r] == [ui_text.BTN_REQUEST_JOIN] * 2 + [ui_text.BTN_TRY_AGAIN]
    assert rows[0][0].url == "https://t.me/+req"

    await join_request.on_chat_join_request(env.client, _join(-1001))
    env.deliver.assert_not_awaited()  # second channel still missing

    await join_request.on_chat_join_request(env.client, _join(-1002))
    env.deliver.assert_awaited_once_with(env.client, USER, USER, "file1")
    env.client.delete_messages.assert_awaited_once_with(USER, PROMPT_ID)
    assert env.gate_db.req_marked == [USER]  # per-user timer starts

    await join_request.on_chat_join_request(env.client, _join(-1002))  # duplicate update
    env.deliver.assert_awaited_once()

    # Timer: the next press is not asked again.
    assert await req_fsub.check_verification_gates(env.client, _press_event(), "file2") is True


@pytest.mark.asyncio
async def test_concurrent_duplicate_updates_send_once(env):
    await req_fsub.check_verification_gates(env.client, _press_event(), "file1")
    await join_request.on_chat_join_request(env.client, _join(-1001))
    await asyncio.gather(*(join_request.on_chat_join_request(env.client, _join(-1002)) for _ in range(3)))
    env.deliver.assert_awaited_once()


@pytest.mark.asyncio
async def test_unknown_channel_join_request_is_ignored(env):
    await req_fsub.check_verification_gates(env.client, _press_event(), "file1")
    await join_request.on_chat_join_request(env.client, _join(-1999))
    assert env.database["join_requests"].docs == {}
    env.deliver.assert_not_awaited()


@pytest.mark.asyncio
async def test_latest_press_wins(env):
    await req_fsub.check_verification_gates(env.client, _press_event(), "file1")
    await req_fsub.check_verification_gates(env.client, _press_event(), "file2")
    for channel in (-1001, -1002):
        await join_request.on_chat_join_request(env.client, _join(channel))
    env.deliver.assert_awaited_once_with(env.client, USER, USER, "file2")


@pytest.mark.asyncio
async def test_waiting_file_survives_restart(env):
    await req_fsub.check_verification_gates(env.client, _press_event(), "file1")
    # New process: fresh store object and memory cache, same persisted database.
    req_fsub._memory_gate_cache.clear()
    restarted = JoinRequestStore(env.database)
    env.monkeypatch.setattr(req_fsub, "join_requests", restarted)
    env.monkeypatch.setattr(join_request, "join_requests", restarted)
    for channel in (-1001, -1002):
        await join_request.on_chat_join_request(env.client, _join(channel))
    env.deliver.assert_awaited_once_with(env.client, USER, USER, "file1")
    names = {kw.get("name") for _, kw in env.database["waiting_files"].indexes}
    assert "waiting_file_ttl" in names


@pytest.mark.asyncio
async def test_join_request_during_bootstrap_is_recorded_then_delivered(env):
    await req_fsub.check_verification_gates(env.client, _press_event(), "file1")
    await join_request.on_chat_join_request(env.client, _join(-1001))
    states = iter([False, False, True])
    env.monkeypatch.setattr(readiness, "is_ready", lambda: next(states, True))
    env.monkeypatch.setattr(join_request, "_READY_POLL_SECONDS", 0)
    await join_request.on_chat_join_request(env.client, _join(-1002))
    env.deliver.assert_awaited_once()


# ── Try Again fallback ───────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_try_again_after_auto_send_does_not_send_twice(env):
    await req_fsub.check_verification_gates(env.client, _press_event(), "file1")
    for channel in (-1001, -1002):
        await join_request.on_chat_join_request(env.client, _join(channel))
    await req_fsub.vgate_check_callback(env.client, _callback())
    env.deliver.assert_awaited_once()


@pytest.mark.asyncio
async def test_try_again_delivers_and_claims_waiting_file(env):
    await req_fsub.check_verification_gates(env.client, _press_event(), "file1")
    env.monkeypatch.setattr(req_fsub, "check_channel_membership", AsyncMock(return_value=VerificationResult.allow("joined")))
    callback = _callback()
    await req_fsub.vgate_check_callback(env.client, callback)
    env.deliver.assert_awaited_once_with(env.client, USER, USER, "file1")
    callback.message.delete.assert_awaited_once()
    assert env.database["waiting_files"].docs[USER]["state"] == "sent"


# ── Lock-out recovery (gate review 3) and honest wording (gate review 9) ─────
@pytest.mark.asyncio
async def test_join_request_record_never_expires(env):
    from datetime import datetime, timedelta, timezone

    await join_request.on_chat_join_request(env.client, _join(-1001))
    doc = env.database["join_requests"].docs[f"{USER}:-1001"]
    assert "expires_at" not in doc
    doc["requested_at"] = datetime.now(timezone.utc) - timedelta(days=60)
    assert await env.store.pending_channels(USER, ["-1001"]) == {"-1001"}
    names = {kw.get("name") for _, kw in env.database["join_requests"].indexes}
    assert "join_request_ttl" not in names


@pytest.mark.asyncio
async def test_failed_record_write_is_retried_once_then_logged_as_error(env, caplog):
    calls = []

    async def flaky(user_id, channel):
        calls.append(channel)
        if len(calls) == 1:
            raise TimeoutError
        return True

    env.monkeypatch.setattr(env.store, "record_request", flaky)
    assert await join_request._record_with_retry(USER, "-1001") is True
    assert len(calls) == 2

    env.monkeypatch.setattr(env.store, "record_request", AsyncMock(return_value=False))
    with caplog.at_level("ERROR"):
        assert await join_request._record_with_retry(USER, "-1001") is False
    assert env.store.record_request.await_count == 2
    assert any(r.levelname == "ERROR" and "join_request_record_failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_try_again_without_record_tells_user_to_request_again(env):
    await req_fsub.check_verification_gates(env.client, _press_event(), "file1")
    callback = _callback()
    await req_fsub.vgate_check_callback(env.client, callback)
    env.deliver.assert_not_awaited()
    text = callback.message.edit_text.await_args.args[0]
    assert text == ui_text.join_request_not_found_text()
    assert "cancel" in text and "Request to Join" in text


def test_auto_send_promise_only_when_every_gate_is_request_to_join():
    request = {"label": "A", "link": "https://t.me/+a", "join_request": True}
    plain = {"label": "B", "link": "https://t.me/b", "join_request": False}
    assert req_fsub._gates_text([request, dict(request)]) == ui_text.force_join_text()
    mixed = req_fsub._gates_text([request, plain])
    assert mixed == ui_text.join_then_try_again_text()
    assert "sent right after" not in mixed and "Try Again" in mixed


# ── Send all + force join (integrate2 gate review 2) ─────────────────────────
_REAL_DELIVER = req_fsub._deliver_file
SENDALL_ID = "sendall_" + "x" * 12  # secrets.token_urlsafe(9) session id


@pytest.fixture
def batch_env(env):
    from plugins import filter as flt

    start = AsyncMock()
    env.monkeypatch.setattr(req_fsub, "_deliver_file", _REAL_DELIVER)
    env.monkeypatch.setattr(flt, "start_episode_batch", start)
    env.monkeypatch.setattr(
        req_fsub, "authorize_user_action", AsyncMock(return_value=SimpleNamespace(allowed=True, config={"k": 1}))
    )
    env.start = start
    return env


@pytest.mark.asyncio
async def test_join_request_auto_send_sends_the_whole_batch(batch_env):
    event = _press_event()
    assert await req_fsub.check_verification_gates(batch_env.client, event, SENDALL_ID) is False
    rows = event.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert all(len(b.callback_data.encode()) <= 64 for r in rows for b in r if b.callback_data)
    for channel in (-1001, -1002):
        await join_request.on_chat_join_request(batch_env.client, _join(channel))
    batch_env.start.assert_awaited_once_with(batch_env.client, USER, USER, "x" * 12, {"k": 1})


@pytest.mark.asyncio
async def test_try_again_sends_the_whole_batch(batch_env):
    await req_fsub.check_verification_gates(batch_env.client, _press_event(), SENDALL_ID)
    batch_env.monkeypatch.setattr(
        req_fsub, "check_channel_membership", AsyncMock(return_value=VerificationResult.allow("joined"))
    )
    callback = _callback()
    callback.data = f"vgate_check#{SENDALL_ID}"
    await req_fsub.vgate_check_callback(batch_env.client, callback)
    batch_env.start.assert_awaited_once_with(batch_env.client, USER, USER, "x" * 12, {"k": 1})


@pytest.mark.asyncio
async def test_batch_after_join_with_expired_session_says_request_expired(monkeypatch):
    from plugins import filter as flt

    monkeypatch.setattr(flt, "db", SimpleNamespace(get_search=AsyncMock(return_value=None)))
    client = SimpleNamespace(send_message=AsyncMock())
    await flt.start_episode_batch(client, USER, USER, "x" * 12, {})
    assert client.send_message.await_args.args == (USER, ui_text.request_expired_text())
