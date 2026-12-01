"""Moving to a new bot: token-bound session names, /start moved, and the
stand-alone notice/broadcast tool for the old bot (all mocked, no Telegram)."""

import asyncio
import importlib.util
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram.errors import ChatAdminRequired, FloodWait, PeerIdInvalid, UserIsBlocked

from plugins.process_lock import bot_id_from_token, resolve_bot_session_name

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("moved_bot", ROOT / "tools" / "moved_bot.py")
moved = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(moved)

TOKEN = "123456:AAsecretpartthatmustneverleak"
OTHER_TOKEN = "777777:BBanothersecret"


def _session_file(path: Path, user_id):
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "CREATE TABLE sessions (dc_id INTEGER PRIMARY KEY, auth_key BLOB, "
            "date INTEGER NOT NULL, user_id INTEGER, is_bot INTEGER)"
        )
        connection.execute("INSERT INTO sessions VALUES (2, x'00', 0, ?, 1)", (user_id,))
        connection.commit()


# ── 1. session name follows the token's bot id ──────────────────────────────

def test_bot_id_from_token_keeps_only_the_public_id():
    assert bot_id_from_token(TOKEN) == "123456"
    for bad in ("", None, "abc:def", ":secret"):
        with pytest.raises(ValueError) as error:
            bot_id_from_token(bad)
        assert "secret" not in str(error.value).replace("<secret>", "")


def test_fresh_runtime_gets_a_bot_id_session_name(tmp_path):
    name = resolve_bot_session_name(tmp_path, TOKEN)
    assert name == "moviehub-123456"
    assert "secret" not in name


def test_legacy_session_of_the_same_bot_is_kept(tmp_path):
    _session_file(tmp_path / "OldBot-all-in-one.session", 123456)
    assert resolve_bot_session_name(tmp_path, TOKEN) == "OldBot-all-in-one"


def test_new_token_never_reuses_the_old_bots_session(tmp_path):
    _session_file(tmp_path / "OldBot-all-in-one.session", 123456)
    assert resolve_bot_session_name(tmp_path, OTHER_TOKEN) == "moviehub-777777"


def test_unreadable_or_unsigned_legacy_session_is_not_reused(tmp_path):
    (tmp_path / "Broken-all-in-one.session").write_bytes(b"not a database")
    _session_file(tmp_path / "Unsigned-all-in-one.session", None)
    assert resolve_bot_session_name(tmp_path, TOKEN) == "moviehub-123456"


def test_own_session_file_wins_and_moved_bot_session_is_ignored(tmp_path):
    _session_file(tmp_path / "OldBot-all-in-one.session", 123456)
    (tmp_path / "moviehub-123456.session").write_bytes(b"x")
    assert resolve_bot_session_name(tmp_path, TOKEN) == "moviehub-123456"
    _session_file(tmp_path / "moved-777777.session", 777777)
    assert resolve_bot_session_name(tmp_path, OTHER_TOKEN) == "moviehub-777777"


def test_bot_py_builds_the_client_with_the_token_bound_name():
    source = (ROOT / "bot.py").read_text(encoding="utf-8")
    assert "name=resolve_bot_session_name(SESSION_WORKDIR, BOT_TOKEN)" in source


# ── 3. /start moved shows the normal welcome ────────────────────────────────

def _start_message(payload):
    command = ["start"] + ([payload] if payload else [])
    return SimpleNamespace(
        command=command,
        chat=SimpleNamespace(id=5, type=None),
        from_user=SimpleNamespace(id=5, first_name="Tester", mention="Tester"),
        reply_photo=AsyncMock(),
        reply_animation=AsyncMock(),
        reply_text=AsyncMock(),
    )


@pytest.fixture
def start_module(monkeypatch):
    from plugins import start

    monkeypatch.setattr(start, "enforce_user_action", AsyncMock(return_value=SimpleNamespace(allowed=True)))
    monkeypatch.setattr(start.db, "get_config", AsyncMock(return_value={"start_media": "banner.jpg"}))
    monkeypatch.setattr(start.db, "get_total_files", AsyncMock(return_value=10))
    monkeypatch.setattr(start.db, "save_user", AsyncMock(return_value=False))
    monkeypatch.setattr(start.db, "get_user_language", AsyncMock(return_value="en"))
    monkeypatch.setattr(start, "_build_start_ui", lambda *a, **k: ("welcome", None))
    monkeypatch.setattr(start, "_handle_search_payload", AsyncMock())
    return start


@pytest.mark.asyncio
async def test_start_moved_payload_shows_home_not_a_search(start_module):
    message = _start_message("moved")
    await start_module.start_handler(SimpleNamespace(me=SimpleNamespace(username="NewBot")), message)
    start_module._handle_search_payload.assert_not_awaited()
    assert message.reply_photo.await_args.kwargs["caption"] == "welcome"


@pytest.mark.asyncio
async def test_other_bare_payloads_are_still_searched(start_module):
    message = _start_message("leo")
    await start_module.start_handler(SimpleNamespace(me=SimpleNamespace(username="NewBot")), message)
    assert start_module._handle_search_payload.await_args.args[-1] == "leo"
    message.reply_photo.assert_not_awaited()


# ── 2. the moved notice bot ─────────────────────────────────────────────────

EXPECTED_TEXT = (
    "📢 <b>Example Hub is moving to a new bot!</b>\n\n"
    "@OldBot will shut down soon. Our new home is <b>Example New Bot</b> 👉 @ExampleNewBot\n\n"
    "✅ Same movies and series, same search, new look\n\n"
    "👥 <b>Group admins:</b> please add it to your group as admin, so searches keep working."
)
NEW = moved.NewBot("ExampleNewBot", "Example New Bot")


@pytest.fixture(autouse=True)
def example_brand(monkeypatch):
    monkeypatch.setenv("BOT_NAME", "Example Hub")


def test_announcement_wording_and_buttons(monkeypatch):
    monkeypatch.setenv("NEW_BOT_USERNAME", "@ExampleNewBot")
    monkeypatch.setenv("NEW_BOT_NAME", "Example New Bot")
    new = moved.NewBot.from_env()
    assert (new.username, new.name) == ("ExampleNewBot", "Example New Bot")
    assert moved.announcement("OldBot", new) == EXPECTED_TEXT
    rows = moved.moved_markup(new).inline_keyboard
    assert [(b.text, b.url) for row in rows for b in row] == [
        ("🚀 Open Example New Bot", "https://t.me/ExampleNewBot?start=moved"),
        ("➕ Add to your group", "https://t.me/ExampleNewBot?startgroup=true"),
    ]


def test_new_bot_has_no_built_in_default(monkeypatch):
    monkeypatch.delenv("NEW_BOT_USERNAME", raising=False)
    with pytest.raises(SystemExit, match="NEW_BOT_USERNAME"):
        moved.NewBot.from_env()
    assert moved.NewBot("ExampleNewBot").name == "ExampleNewBot"  # display name is optional


def test_group_cooldown_allows_one_notice_per_six_hours():
    cooldown = moved.GroupCooldown()
    assert cooldown.allow(-1, now=0)
    assert not cooldown.allow(-1, now=6 * 3600 - 1)
    assert cooldown.allow(-2, now=10)
    assert cooldown.allow(-1, now=6 * 3600)


def _client(username="OldBot"):
    return SimpleNamespace(me=SimpleNamespace(username=username))


@pytest.mark.asyncio
async def test_private_chat_always_gets_the_card():
    notice = moved.MovedNotice(NEW)
    message = SimpleNamespace(reply_text=AsyncMock())
    await notice.private(_client(), message)
    await notice.private(_client(), message)
    assert message.reply_text.await_count == 2
    args, kwargs = message.reply_text.await_args
    assert args[0] == EXPECTED_TEXT
    assert kwargs["reply_markup"].inline_keyboard[0][0].url.endswith("?start=moved")


@pytest.mark.asyncio
async def test_group_reply_is_rate_limited_and_auto_deleted():
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    notice = moved.MovedNotice(NEW, sleep=fake_sleep)
    sent = SimpleNamespace(delete=AsyncMock())
    message = SimpleNamespace(chat=SimpleNamespace(id=-100), reply_text=AsyncMock(return_value=sent))
    await notice.group(_client(), message)
    await notice.group(_client(), message)  # within 6 hours: ignored
    await asyncio.gather(*list(notice._tasks))
    assert message.reply_text.await_count == 1
    assert slept == [600]
    sent.delete.assert_awaited_once()


def test_handlers_registered_without_other_bot_features():
    added = []
    moved.register_handlers(SimpleNamespace(add_handler=added.append), moved.MovedNotice(NEW))
    assert len(added) == 2


# ── broadcast ───────────────────────────────────────────────────────────────

class FakeDatabase:
    def __init__(self, users, groups, banned=()):
        self.users, self.groups, self.banned = users, groups, list(banned)

    async def get_banned_users(self):
        return self.banned

    async def iter_user_ids_after(self, after_id=None):
        for uid in self.users:
            yield uid

    async def iter_broadcast_groups_after(self, after_id=None):
        for gid in self.groups:
            yield gid


@pytest.mark.asyncio
async def test_broadcast_counts_handles_floodwait_and_resumes(tmp_path):
    database = FakeDatabase(users=[1, 2, 3, 4], groups=[-1001], banned=[4])
    outcomes = {1: [None], 2: [UserIsBlocked()], 3: [FloodWait(value=3), None], -1001: [ChatAdminRequired()]}
    sent_to = []

    async def send_message(chat_id, text, **kwargs):
        sent_to.append(chat_id)
        result = outcomes[chat_id].pop(0)
        if result is not None:
            raise result

    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    client = SimpleNamespace(send_message=send_message)
    summary = await moved.broadcast(client, database, tmp_path, old="OldBot", new=NEW, sleep=fake_sleep)
    assert (summary["sent"], summary["failed"], summary["blocked"]) == (2, 1, 1)
    assert sent_to == [1, 2, 3, 3, -1001]  # banned user 4 skipped, 3 retried after FloodWait
    assert 4 in slept and all(s <= 4 for s in slept)
    assert slept.count(moved.SEND_INTERVAL_SECONDS) == 4
    lines = [json.loads(line) for line in (tmp_path / moved.PROGRESS_FILE).read_text().splitlines()]
    assert {row["id"]: row["r"] for row in lines} == {1: "sent", 2: "blocked", 3: "sent", -1001: "failed"}

    # A re-run resends nothing that was sent or blocked; only the failed group is retried.
    outcomes[-1001] = [None]
    sent_to.clear()
    summary = await moved.broadcast(client, database, tmp_path, old="OldBot", new=NEW, sleep=fake_sleep)
    assert sent_to == [-1001]
    assert summary["already_done"] == 3 and summary["sent"] == 1


@pytest.mark.asyncio
async def test_uncertain_sends_are_not_repeated_and_peer_invalid_is_permanent(tmp_path):
    database = FakeDatabase(users=[1, 2], groups=[])
    sent_to = []

    async def send_message(chat_id, text, **kwargs):
        sent_to.append(chat_id)
        raise {1: TimeoutError(), 2: PeerIdInvalid()}[chat_id]

    client = SimpleNamespace(send_message=send_message)
    sleep = AsyncMock()
    summary = await moved.broadcast(client, database, tmp_path, old="O", new=NEW, sleep=sleep)
    assert (summary["uncertain"], summary["unreachable"]) == (1, 1)

    sent_to.clear()
    summary = await moved.broadcast(client, database, tmp_path, old="O", new=NEW, sleep=sleep)
    assert sent_to == [] and summary["to_send"] == 0
    await moved.broadcast(client, database, tmp_path, old="O", new=NEW, retry_uncertain=True, sleep=sleep)
    assert sent_to == [1]  # only on request, and never the unreachable chat


@pytest.mark.asyncio
async def test_dry_run_only_counts(tmp_path):
    database = FakeDatabase(users=[1, 2], groups=[-1001, -1002])
    summary = await moved.broadcast(None, database, tmp_path, old="", new=NEW, dry_run=True)
    assert summary["users"] == 2 and summary["groups"] == 2 and summary["to_send"] == 4
    assert not (tmp_path / moved.PROGRESS_FILE).exists()


def test_main_refuses_to_start_without_old_token(monkeypatch, capsys):
    monkeypatch.setattr(moved, "load_dotenv", lambda *a, **k: None)
    monkeypatch.delenv("OLD_BOT_TOKEN", raising=False)
    assert moved.main([]) == 2
    assert "OLD_BOT_TOKEN is not set" in capsys.readouterr().out


def test_main_refuses_to_start_without_new_bot_username(monkeypatch, capsys):
    monkeypatch.setattr(moved, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("OLD_BOT_TOKEN", "777777:BBanothersecret")
    monkeypatch.delenv("NEW_BOT_USERNAME", raising=False)
    assert moved.main([]) == 2
    out = capsys.readouterr().out
    assert "NEW_BOT_USERNAME is not set" in out and "secret" not in out


def test_moved_bot_session_name_uses_only_the_bot_id(monkeypatch, tmp_path):
    monkeypatch.setenv("API_ID", "1")
    monkeypatch.setenv("API_HASH", "h")
    captured = {}
    monkeypatch.setattr(moved, "Client", lambda **kwargs: captured.update(kwargs) or kwargs)
    moved.build_client(OTHER_TOKEN, tmp_path)
    assert captured["name"] == "moved-777777"
    assert captured["workdir"] == str(tmp_path)
    assert captured["no_updates"] is False
    # --broadcast never shares the notice bot's session file.
    moved.build_client(OTHER_TOKEN, tmp_path, broadcast=True)
    assert captured["name"] == "moved-777777-broadcast"
    assert captured["no_updates"] is True


# ── reminders until each chat has moved ─────────────────────────────────────


class _Cursor:
    def __init__(self, docs):
        self.docs = docs

    def __aiter__(self):
        async def gen():
            for doc in self.docs:
                yield doc
        return gen()


class _RemindDB:
    def __init__(self, users, groups, moved):
        self._users, self._groups, self._moved = users, groups, moved
        self.users_col = SimpleNamespace(find=lambda query, proj: _Cursor(
            [{"_id": u} for u in query["_id"]["$in"] if u in self._moved]))

    async def get_banned_users(self):
        return []

    async def iter_user_ids_after(self):
        for u in self._users:
            yield u

    async def iter_broadcast_groups_after(self):
        for g in self._groups:
            yield g


class _RemindClient:
    def __init__(self, groups_with_bot=(), blocked=(), unsure=(), flood_on=None):
        self.sent, self.deleted, self.next_id = [], [], 100
        self.groups_with_bot, self.blocked = set(groups_with_bot), set(blocked)
        self.unsure, self.flood_on = set(unsure), flood_on

    async def send_message(self, chat_id, text, **_):
        if chat_id in self.blocked:
            raise moved.UserIsBlocked()
        if chat_id == self.flood_on:
            self.flood_on = None
            raise moved.FloodWait(1)
        self.next_id += 1
        self.sent.append(chat_id)
        return SimpleNamespace(id=self.next_id)

    async def delete_messages(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    async def get_chat_member(self, chat_id, user):
        assert user == "ExampleNewBot"  # by username, never by id
        if chat_id in self.unsure:
            raise RuntimeError("lookup failed")
        if chat_id not in self.groups_with_bot:
            raise moved.UserNotParticipant()
        return SimpleNamespace(status="ChatMemberStatus.MEMBER")


class _NewClient:
    def __init__(self, started=(), unsure=()):
        self.started, self.unsure = set(started), set(unsure)

    async def send_chat_action(self, user_id, action):
        assert action == moved.ChatAction.CANCEL
        if user_id in self.unsure:
            raise RuntimeError("timeout")
        if user_id not in self.started:
            raise moved.PeerIdInvalid()


async def _no_sleep(_):
    return None


def _round(client, new_client, db, state, **kwargs):
    async def mark(user_id, bot_id):
        db._moved.add(user_id)

    db.mark_bot_user = mark
    return asyncio.run(moved.remind_round(
        client, new_client, db, state, "t", None, NEW, "999", sleep=_no_sleep, **kwargs))


def test_reminders_only_reach_chats_known_not_to_have_moved():
    # 1 not moved, 2 recorded, 3 blocked, 4 started before the record existed, 5 unsure
    db = _RemindDB(users=[1, 2, 3, 4, 5], groups=[-10, -20, -30], moved={2})
    client = _RemindClient(groups_with_bot={-20}, blocked={3}, unsure={-30})
    state = {"last": {"1": 50, "4": 55, "-20": 60}}
    summary = _round(client, _NewClient(started={4}, unsure={5}), db, state)
    assert client.sent == [1, -10]
    assert set(client.deleted) == {(1, 50), (4, 55), (-20, 60)}
    assert state["dead"] == [3] and state["last"] == {"1": 101, "-10": 102}
    assert summary == {"sent": 2, "moved": 3, "unsure": 2, "dead": 1, "failed": 0, "limit": 0}
    assert 4 in db._moved


def test_interrupted_reminder_round_continues_without_repeats():
    db = _RemindDB(users=[1, 2, 3], groups=[], moved=set())
    client, state = _RemindClient(flood_on=2), {}
    with pytest.raises(moved.FloodWait):
        _round(client, _NewClient(), db, state)
    assert client.sent == [1] and state["round"] == [1]
    _round(client, _NewClient(), db, state)
    assert client.sent == [1, 2, 3]


def test_reminder_dry_run_sends_and_changes_nothing():
    db = _RemindDB(users=[1, 2], groups=[-20], moved=set())
    client, state = _RemindClient(groups_with_bot={-20}), {"last": {"2": 9}}
    summary = _round(client, _NewClient(started={2}), db, state, dry_run=True)
    assert client.sent == [] and client.deleted == [] and db._moved == set()
    assert state["last"] == {"2": 9} and state["round"] == []
    assert summary["sent"] == 1 and summary["moved"] == 2
    assert state["would_send"] == [1]
