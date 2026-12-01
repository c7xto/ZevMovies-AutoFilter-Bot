"""Mini app bot side: send-job claim/lease/requeue, no double send, the
force-join path for a job (DM prompt, waiting batch sent on join), banned
users, the menu button sync and the start-screen web app button."""

import asyncio
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pymongo import ReturnDocument
from pyrogram import raw
from pyrogram.enums import ChatType

from database.join_requests import JoinRequestStore
from plugins import filter as filter_module
from plugins import join_request, req_fsub, webapp_jobs
from plugins.access_policy import AccessDecision
from plugins.start import _build_start_ui, _private_webapp_url
from verification import VerificationResult

USER = 42


# ── In-memory Mongo stand-in (no awaits inside, so each call is atomic) ───────
def _match(doc, query):
    for key, expected in query.items():
        actual = doc.get(key)
        if isinstance(expected, dict) and any(k.startswith("$") for k in expected):
            for op, arg in expected.items():
                if op == "$lt" and not (actual is not None and actual < arg):
                    return False
                if op == "$gt" and not (actual is not None and actual > arg):
                    return False
                if op == "$gte" and not (actual is not None and actual >= arg):
                    return False
                if op == "$in" and actual not in arg:
                    return False
        elif actual != expected:
            return False
    return True


def _apply(doc, update):
    doc.update(update.get("$set", {}))
    for key, amount in update.get("$inc", {}).items():
        doc[key] = doc.get(key, 0) + amount
    for key in update.get("$unset", {}):
        doc.pop(key, None)
    for key, value in update.get("$addToSet", {}).items():
        values = doc.setdefault(key, [])
        if value not in values:
            values.append(value)


class FakeCollection:
    def __init__(self):
        self.docs = {}

    async def create_index(self, *args, **kwargs):
        return None

    async def insert_one(self, doc):
        self.docs[doc["_id"]] = dict(doc)

    async def replace_one(self, flt, document, upsert=False):
        self.docs[flt["_id"]] = {"_id": flt["_id"], **document}

    async def find_one(self, query, projection=None):
        return next((dict(d) for d in self.docs.values() if _match(d, query)), None)

    async def find_one_and_update(self, query, update, sort=None, return_document=ReturnDocument.BEFORE, upsert=False):
        docs = [d for d in self.docs.values() if _match(d, query)]
        if sort:
            field, direction = sort[0]
            docs.sort(key=lambda d: d.get(field), reverse=direction < 0)
        if not docs:
            return None
        doc = docs[0]
        before = {k: (list(v) if isinstance(v, list) else v) for k, v in doc.items()}
        _apply(doc, update)
        return dict(doc) if return_document == ReturnDocument.AFTER else before

    async def update_one(self, query, update, upsert=False):
        for doc in self.docs.values():
            if _match(doc, query):
                _apply(doc, update)
                return SimpleNamespace(modified_count=1)
        return SimpleNamespace(modified_count=0)

    async def update_many(self, query, update):
        matched = [d for d in self.docs.values() if _match(d, query)]
        for doc in matched:
            _apply(doc, update)
        return SimpleNamespace(modified_count=len(matched))


class FakeDatabase(dict):
    def __missing__(self, name):
        self[name] = FakeCollection()
        return self[name]


def _evaluation(status, missing=()):
    result = {"pass": VerificationResult.allow(), "deny": VerificationResult.deny("not_a_member")}[status]
    return req_fsub.GateEvaluation(result, list(missing), ())


MISSING = [{"label": "Movie Hub", "link": "https://t.me/+req", "join_request": True}]


@pytest.fixture
def env(monkeypatch):
    ops = FakeDatabase()
    jobs = ops[webapp_jobs.JOBS_COLLECTION]
    files = {f"f{i}": {"file_id": f"tg{i}", "file_name": f"Movie {i}.mkv"} for i in range(1, 6)}
    fake_db = SimpleNamespace(main_db=ops, get_file=AsyncMock(side_effect=lambda fid: files.get(fid)))
    monkeypatch.setattr(webapp_jobs, "db", fake_db)
    monkeypatch.setattr(webapp_jobs, "GAP_SECONDS", 0)
    access = {"decision": AccessDecision(True, "file_delivery", {"auto_delete_time": 600})}
    monkeypatch.setattr(webapp_jobs, "authorize_user_action", AsyncMock(side_effect=lambda *a, **k: access["decision"]))

    @asynccontextmanager
    async def no_guard(*_args, **_kwargs):
        yield

    monkeypatch.setattr(webapp_jobs, "delivery_guard", no_guard)
    sent = []

    async def fake_send(client, *, chat_id, user_id, file_obj_id, file_data, config, route, warn=True):
        sent.append((chat_id, file_obj_id, warn))
        return True

    monkeypatch.setattr(filter_module, "_send_cached_file", fake_send)
    gate = {"evaluation": _evaluation("pass")}
    monkeypatch.setattr(req_fsub, "_collect_outstanding_gates", AsyncMock(side_effect=lambda *a: gate["evaluation"]))
    monkeypatch.setattr(req_fsub, "_persist_passed_gate_state", AsyncMock())
    store = JoinRequestStore(FakeDatabase())
    monkeypatch.setattr(req_fsub, "join_requests", store)
    monkeypatch.setattr(join_request, "join_requests", store)
    prompt = SimpleNamespace(id=77, chat=SimpleNamespace(id=USER))
    client = SimpleNamespace(send_message=AsyncMock(return_value=prompt), delete_messages=AsyncMock())
    return SimpleNamespace(jobs=jobs, sent=sent, gate=gate, access=access, store=store, client=client, fake_db=fake_db)


async def _queue(jobs, job_id, file_ids, created_at=1.0):
    await jobs.insert_one(
        {"_id": job_id, "user_id": USER, "file_ids": file_ids, "created_at": created_at, "state": "queued", "attempts": 0}
    )


# ── Claim, lease, requeue ────────────────────────────────────────────────────
async def test_claim_takes_oldest_once_with_lease(env):
    await _queue(env.jobs, "b", ["f1"], created_at=2.0)
    await _queue(env.jobs, "a", ["f1"], created_at=1.0)
    first = await webapp_jobs.claim_job(env.jobs, now=100.0)
    assert first["_id"] == "a" and first["state"] == "working" and first["attempts"] == 1
    assert first["lease_until"] == 100.0 + webapp_jobs.LEASE_SECONDS and first["lease_token"]
    assert (await webapp_jobs.claim_job(env.jobs))["_id"] == "b"
    assert await webapp_jobs.claim_job(env.jobs) is None


async def test_stale_job_requeued_once_then_failed(env):
    await _queue(env.jobs, "j", ["f1"])
    await webapp_jobs.claim_job(env.jobs, now=0.0)
    late = webapp_jobs.LEASE_SECONDS + 1
    await webapp_jobs.requeue_stale(env.jobs, now=late - 2)  # lease still valid
    assert env.jobs.docs["j"]["state"] == "working"
    await webapp_jobs.requeue_stale(env.jobs, now=late)
    assert env.jobs.docs["j"]["state"] == "queued" and "lease_token" not in env.jobs.docs["j"]
    again = await webapp_jobs.claim_job(env.jobs, now=late)
    assert again["attempts"] == 2
    await webapp_jobs.requeue_stale(env.jobs, now=late * 3)
    assert env.jobs.docs["j"]["state"] == "failed" and env.jobs.docs["j"]["error"] == "lease_expired"


# ── Delivery ─────────────────────────────────────────────────────────────────
async def test_gate_pass_delivers_every_file_to_dm_and_marks_done(env):
    await _queue(env.jobs, "j", ["f1", "f2", "f3"])
    job = await webapp_jobs.claim_job(env.jobs)
    await webapp_jobs.process_job(env.client, job)
    assert env.sent == [(USER, "f1", True), (USER, "f2", True), (USER, "f3", True)]
    assert env.jobs.docs["j"]["state"] == "done"
    req_fsub._collect_outstanding_gates.assert_awaited_once()


async def test_no_double_send_on_rerun_requeue_or_lost_lease(env):
    await _queue(env.jobs, "j", ["f1", "f2"])
    job = await webapp_jobs.claim_job(env.jobs)
    env.jobs.docs["j"]["sent_ids"] = ["f1"]  # an earlier attempt sent f1
    await webapp_jobs.process_job(env.client, job)
    assert [s[1] for s in env.sent] == ["f2"]
    await webapp_jobs.process_job(env.client, job)  # same claim again
    assert [s[1] for s in env.sent] == ["f2"]
    # A worker whose lease was taken over sends nothing.
    await _queue(env.jobs, "k", ["f3"])
    stale = await webapp_jobs.claim_job(env.jobs)
    env.jobs.docs["k"]["lease_token"] = "someone-else"
    await webapp_jobs.process_job(env.client, stale)
    assert [s[1] for s in env.sent] == ["f2"]


async def test_first_failure_stops_batch_with_note(env, monkeypatch):
    await _queue(env.jobs, "j", ["f1", "gone", "f2"])
    job = await webapp_jobs.claim_job(env.jobs)
    await webapp_jobs.process_job(env.client, job)
    assert [s[1] for s in env.sent] == ["f1"]
    note = env.client.send_message.await_args.args[1]
    assert "Stopped after 1 of 3" in note
    assert env.jobs.docs["j"]["state"] == "failed"


async def test_send_exception_fails_job_and_tells_user(env, monkeypatch):
    class FloodWait(Exception):
        pass

    async def flaky_send(client, *, chat_id, user_id, file_obj_id, file_data, config, route, warn=True):
        if file_obj_id == "f2":
            raise FloodWait()
        env.sent.append((chat_id, file_obj_id, warn))
        return True

    monkeypatch.setattr(filter_module, "_send_cached_file", flaky_send)
    await _queue(env.jobs, "j", ["f1", "f2", "f3"])
    job = await webapp_jobs.claim_job(env.jobs)
    await webapp_jobs._run_job(env.client, job, asyncio.Semaphore(0))
    assert [s[1] for s in env.sent] == ["f1"]
    assert env.jobs.docs["j"]["state"] == "failed"
    assert env.jobs.docs["j"]["error"] == "send_error:FloodWait"
    note = env.client.send_message.await_args.args[1]
    assert "Stopped after 1 of 3" in note and "tap Send again" in note
    # Not left "working", so a lease requeue cannot end it "done" with f2 skipped.
    await webapp_jobs.requeue_stale(env.jobs, now=time.time() + webapp_jobs.LEASE_SECONDS * 3)
    assert env.jobs.docs["j"]["state"] == "failed"


async def test_banned_user_is_skipped_silently(env):
    env.access["decision"] = AccessDecision(False, "file_delivery", {}, reason="banned", message="banned")
    await _queue(env.jobs, "j", ["f1"])
    await webapp_jobs.process_job(env.client, await webapp_jobs.claim_job(env.jobs))
    assert env.sent == [] and env.client.send_message.await_count == 0
    assert env.jobs.docs["j"]["state"] == "failed" and env.jobs.docs["j"]["error"] == "banned"
    req_fsub._collect_outstanding_gates.assert_not_awaited()


# ── Force-join path ──────────────────────────────────────────────────────────
async def test_gate_blocked_batch_waits_and_is_sent_on_join(env):
    env.gate["evaluation"] = _evaluation("deny", MISSING)
    await _queue(env.jobs, "j", ["f1", "f2"])
    await webapp_jobs.process_job(env.client, await webapp_jobs.claim_job(env.jobs))
    assert env.sent == [] and env.jobs.docs["j"]["state"] == "waiting_join"
    chat_id, _text = env.client.send_message.await_args.args
    assert chat_id == USER
    markup = env.client.send_message.await_args.kwargs["reply_markup"]
    callbacks = [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]
    assert "vgate_check#webapp_j" in callbacks
    waiting = await env.store.get_waiting(USER)
    assert waiting["file_obj_id"] == "webapp_j" and waiting["prompt_message_id"] == 77

    env.gate["evaluation"] = _evaluation("pass")  # the join request arrived
    assert await join_request.deliver_waiting_file(env.client, USER) is True
    assert [s[1] for s in env.sent] == ["f1", "f2"]
    assert env.jobs.docs["j"]["state"] == "done"
    env.client.delete_messages.assert_awaited_once_with(USER, 77)
    # A duplicate join update or a late Try Again sends nothing more.
    assert await join_request.deliver_waiting_file(env.client, USER) is False
    await req_fsub._deliver_file(env.client, USER, USER, "webapp_j")
    assert len(env.sent) == 2


async def test_waiting_job_with_objectid_is_found_from_its_key(env):
    from bson import ObjectId

    job_id = ObjectId()
    await _queue(env.jobs, job_id, ["f1"])
    env.jobs.docs[job_id]["state"] = "waiting_join"
    await req_fsub._deliver_file(env.client, USER, USER, webapp_jobs.waiting_key(job_id))
    assert [s[1] for s in env.sent] == ["f1"] and env.jobs.docs[job_id]["state"] == "done"


async def test_waiting_job_gone_tells_user_it_expired(env):
    await req_fsub._deliver_file(env.client, USER, USER, "webapp_missing")
    assert "expired" in env.client.send_message.await_args.args[1]
    assert env.sent == []


# ── Menu button ──────────────────────────────────────────────────────────────
async def test_menu_button_set_only_on_change(monkeypatch):
    config = {"_id": "bot_config", "webapp_url": "https://a.trycloudflare.com"}
    col = SimpleNamespace(find_one=AsyncMock(side_effect=lambda *a, **k: dict(config)))
    monkeypatch.setattr(webapp_jobs, "db", SimpleNamespace(config_col=col))
    client = SimpleNamespace(invoke=AsyncMock())

    last = await webapp_jobs.sync_menu_button(client)
    request = client.invoke.await_args.args[0]
    assert isinstance(request.user_id, raw.types.InputUserEmpty)
    assert request.button.url == "https://a.trycloudflare.com" and request.button.text == "🎬 Movies"
    last = await webapp_jobs.sync_menu_button(client, last)
    assert client.invoke.await_count == 1  # unchanged: no call
    config["webapp_url"] = "https://b.trycloudflare.com"
    last = await webapp_jobs.sync_menu_button(client, last)
    assert client.invoke.await_count == 2 and client.invoke.await_args.args[0].button.url.startswith("https://b.")
    config["webapp_enabled"] = False
    last = await webapp_jobs.sync_menu_button(client, last)
    assert isinstance(client.invoke.await_args.args[0].button, raw.types.BotMenuButtonDefault)
    assert last is None


async def test_menu_button_not_reset_on_start_without_url(monkeypatch):
    config = {"_id": "bot_config"}
    col = SimpleNamespace(find_one=AsyncMock(side_effect=lambda *a, **k: dict(config)))
    monkeypatch.setattr(webapp_jobs, "db", SimpleNamespace(config_col=col))
    client = SimpleNamespace(invoke=AsyncMock())
    last = await webapp_jobs.sync_menu_button(client)
    last = await webapp_jobs.sync_menu_button(client, last)
    assert client.invoke.await_count == 0 and last is None  # BotFather's button is kept
    config["webapp_url"] = "https://a.trycloudflare.com"
    last = await webapp_jobs.sync_menu_button(client, last)
    config["webapp_url"] = ""
    last = await webapp_jobs.sync_menu_button(client, last)
    assert client.invoke.await_count == 2  # set by us, then reset by us
    assert isinstance(client.invoke.await_args.args[0].button, raw.types.BotMenuButtonDefault)


@pytest.mark.parametrize("url,ok", [
    ("https://lucky-cat.trycloudflare.com", True),
    ("https://movies.example.com/app/?v=2", True),
    ("  https://Lucky-Cat.trycloudflare.com  ", True),
    ("http://lucky-cat.trycloudflare.com", False),
    ("https://", False),
    ("https://localhost", False),
    ("https://127.0.0.1", False),
    ("https://user@evil.com", False),
    ("https://evil.com:8443", False),
    ("https://ev il.com", False),
    ("https://evil.com/\"><b>", False),
    ("https://-bad-.com", False),
    ("https://évil.com", False),
    ("javascript:alert(1)", False),
    ("", False),
])
def test_webapp_url_is_validated_strictly(url, ok):
    assert webapp_jobs.webapp_url({"webapp_url": url}) == (url.strip() if ok else None)


# ── Start screen button ──────────────────────────────────────────────────────
def _labels(markup):
    return [[b.text for b in row] for row in markup.inline_keyboard]


def test_start_button_only_in_private_with_url():
    url = "https://a.trycloudflare.com"
    private, group = SimpleNamespace(type=ChatType.PRIVATE), SimpleNamespace(type=ChatType.SUPERGROUP)
    assert _private_webapp_url({"webapp_url": url}, private) == url
    assert _private_webapp_url({"webapp_url": url}, group) is None
    assert _private_webapp_url({}, private) is None
    assert _private_webapp_url({"webapp_url": url, "webapp_enabled": False}, private) is None

    _, plain = _build_start_ui({}, "M", 10, "Bot", "https://t.me/u", "https://t.me/g")
    assert [len(r) for r in plain.inline_keyboard] == [2, 2, 2, 1]  # credit and contact share a row
    assert not any(getattr(b, "web_app", None) for row in plain.inline_keyboard for b in row)

    _, with_app = _build_start_ui({}, "M", 10, "Bot", "https://t.me/u", "https://t.me/g", webapp_url=url)
    rows = with_app.inline_keyboard
    assert [len(r) for r in rows] == [2, 2, 2, 1, 1]  # credit row before the webapp row
    # A callback, never a web_app button: the start message must not keep a URL
    # that dies when the quick tunnel restarts.
    assert rows[3][0].text == "🎬 Browse movies" and rows[3][0].callback_data == "webapp_open"
    assert not any(getattr(b, "web_app", None) for row in rows for b in row)
    assert "startgroup" in rows[4][0].url


async def test_browse_movies_answers_with_the_current_url(monkeypatch):
    from plugins import start

    config = {"webapp_url": "https://b.trycloudflare.com"}
    # A fresh read of bot_config, not the cached config (it can lag the tunnel URL).
    col = SimpleNamespace(find_one=AsyncMock(side_effect=lambda *a, **k: dict(config)))
    monkeypatch.setattr(webapp_jobs, "db", SimpleNamespace(config_col=col))
    sent = AsyncMock()
    monkeypatch.setattr(start, "send_message_resilient", sent)
    monkeypatch.setattr(start, "answer_callback_safely", AsyncMock())
    callback = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(id=USER, type=ChatType.PRIVATE)))

    await start.webapp_open_callback(SimpleNamespace(), callback)
    _, chat_id, text = sent.await_args.args
    button = sent.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert chat_id == USER and "🎬 Movies button" in text
    assert button.web_app.url == "https://b.trycloudflare.com"

    config["webapp_url"] = ""  # tunnel down
    await start.webapp_open_callback(SimpleNamespace(), callback)
    assert "offline" in sent.await_args.args[2] and sent.await_args.kwargs["reply_markup"] is None


async def test_bot_username_is_stored_only_when_it_changes(monkeypatch):
    config = {"_id": "bot_config"}
    col = SimpleNamespace(
        find_one=AsyncMock(side_effect=lambda *a, **k: dict(config)),
        update_one=AsyncMock(side_effect=lambda q, u: config.update(u["$set"])),
    )
    monkeypatch.setattr(webapp_jobs, "db", SimpleNamespace(config_col=col))
    client = SimpleNamespace(me=SimpleNamespace(username="MovieHubBot"))
    assert await webapp_jobs.remember_bot_username(client) is True
    assert config["bot_username"] == "MovieHubBot" and col.update_one.await_count == 1
    assert await webapp_jobs.remember_bot_username(client) is True
    assert col.update_one.await_count == 1  # unchanged: no write
    assert await webapp_jobs.remember_bot_username(SimpleNamespace(me=None)) is False
    assert await webapp_jobs.remember_bot_username(SimpleNamespace(me=SimpleNamespace(username="a b"))) is False
    assert col.update_one.await_count == 1
