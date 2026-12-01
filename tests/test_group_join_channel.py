"""A group's own force-join channel: deep link, gate check, /settings, clearing. Offline."""

import asyncio
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import ContinuePropagation, StopPropagation  # noqa: E402
from pyrogram.enums import ChatMemberStatus, ChatType  # noqa: E402

from plugins import group_connect, group_manager, group_settings, join_request, req_fsub, start  # noqa: E402
from verification import VerificationResult, VerificationStatus  # noqa: E402

BOT = SimpleNamespace(username="MyMovieBot", id=1)
FILE = "a" * 24
GROUP = -1001234567890
CHANNEL = -1009876543210
CHAT = -5  # the group where /settings is used
USER = 7
PROMPT_ID = 55
TOKEN = f"{FILE}_g{GROUP}"
DOC = {"_id": FILE, "file_name": "Leo.2023.mkv", "file_size": 1}


@pytest.fixture(autouse=True)
def _fresh_state():
    group_settings._options_cache.clear()
    group_settings._awaiting_channel.clear()
    req_fsub._memory_gate_cache.clear()
    yield
    group_settings._awaiting_channel.clear()
    req_fsub._memory_gate_cache.clear()


def _callbacks(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row if button.callback_data]


# ── deep link ─────────────────────────────────────────────────────────────────


def test_group_id_round_trips_through_the_button_and_the_parser():
    rows = group_connect._build_group_buttons([DOC], "bot", "sess", 0, 1, 1, delete_seconds=600, group_id=GROUP)
    payload = rows[0][0].url.split("?start=", 1)[1]
    assert len(payload) <= 64 and re.fullmatch(r"[A-Za-z0-9_-]+", payload)  # Telegram's deep-link limits
    assert start.parse_file_payload(payload.removeprefix("file_")) == (FILE, 600, GROUP)

    plain = group_connect._file_url_button(DOC, "bot").url.split("?start=file_", 1)[1]
    assert start.parse_file_payload(plain) == (FILE, None, None)
    assert start.parse_file_payload(f"{FILE}_d300") == (FILE, 300, None)
    assert start.parse_file_payload(f"{FILE}_g{GROUP}") == (FILE, None, GROUP)
    assert req_fsub.split_group_token(req_fsub.group_token(FILE, GROUP)) == (FILE, GROUP)
    assert req_fsub.split_group_token(FILE) == (FILE, None)
    assert req_fsub.split_group_token("sendall_abc_g5") == ("sendall_abc_g5", None)


@pytest.mark.asyncio
async def test_file_link_hands_the_group_to_the_gate_check(monkeypatch):
    gates = AsyncMock(return_value=False)
    monkeypatch.setattr(start, "enforce_user_action", AsyncMock(
        return_value=SimpleNamespace(allowed=True, config={})))
    monkeypatch.setattr(start.db, "get_file", AsyncMock(return_value={"file_name": "x"}))
    monkeypatch.setattr("plugins.req_fsub.check_verification_gates", gates)
    message = SimpleNamespace(chat=SimpleNamespace(id=USER), from_user=SimpleNamespace(id=USER))

    file_id, seconds, group_id = start.parse_file_payload(f"{FILE}_d600_g{GROUP}")
    await start._handle_file_link(None, message, file_id, delete_seconds_override=seconds, group_id=group_id)
    assert gates.await_args.args[2:] == (FILE, GROUP)
    await start._handle_file_link(None, message, FILE)  # a link without a group
    assert gates.await_args.args[2:] == (FILE, None)


# ── gate check ────────────────────────────────────────────────────────────────


class GateDb:
    """The parts of database.db.db the gate path uses; no global gates."""

    def __init__(self):
        self.verified = {}
        self.update_group = AsyncMock()

    async def get_config(self):
        return {}

    async def get_file(self, _file_obj_id):
        return {"file_name": "x"}

    async def get_verification_cache(self, _user_id, keys):
        return {k: v for k, v in self.verified.items() if k in keys}

    async def mark_gate_verified(self, _user_id, key, interval, grace=900):
        record = {"valid_until": time.time() + interval, "grace_until": time.time() + interval + grace}
        self.verified[key] = record
        return record

    async def invalidate_gate_verification(self, _user_id, key):
        self.verified.pop(key, None)


@pytest.fixture
def gate(monkeypatch):
    channel = {"id": CHANNEL, "title": "Group Channel", "link": "https://t.me/+grp", "join_request": False,
               "private": True}
    groups = {GROUP: {"_id": GROUP, "settings": {"search_mode": "mention", "gate_channel": channel}}}
    database = GateDb()
    membership = AsyncMock(return_value=VerificationResult.deny("not_a_member"))
    store = SimpleNamespace(
        pending_channels=AsyncMock(return_value=set()),
        save_waiting=AsyncMock(return_value=True),
        get_waiting=AsyncMock(return_value={"file_obj_id": TOKEN, "prompt_message_id": PROMPT_ID}),
        claim_waiting=AsyncMock(return_value={
            "file_obj_id": TOKEN, "chat_id": USER, "prompt_chat_id": USER, "prompt_message_id": PROMPT_ID}),
        was_sent=AsyncMock(return_value=False),
    )
    deliver = AsyncMock()
    allowed = AsyncMock(return_value=SimpleNamespace(allowed=True, config={}, message=None))
    monkeypatch.setattr(req_fsub, "db", database)
    monkeypatch.setattr(req_fsub, "join_requests", store)
    monkeypatch.setattr(join_request, "join_requests", store)
    monkeypatch.setattr(req_fsub, "check_channel_membership", membership)
    monkeypatch.setattr(req_fsub, "enforce_user_action", allowed)
    monkeypatch.setattr(req_fsub, "authorize_user_action", allowed)
    monkeypatch.setattr(req_fsub, "answer_callback_safely", AsyncMock())
    monkeypatch.setattr("plugins.filter.deliver_cached_file", deliver)
    monkeypatch.setattr(
        group_settings.db, "get_group", AsyncMock(side_effect=lambda group_id: groups.get(group_id)), raising=False)
    client = SimpleNamespace(
        get_chat=AsyncMock(return_value=SimpleNamespace(title="Group Channel", username=None)),
        get_chat_invite_link=AsyncMock(return_value=SimpleNamespace(
            is_revoked=False, expire_date=None, member_limit=None, creates_join_request=False)),
        create_chat_invite_link=AsyncMock(return_value=SimpleNamespace(invite_link="https://t.me/+req")),
        delete_messages=AsyncMock(),
    )
    return SimpleNamespace(
        channel=channel, db=database, membership=membership, store=store, deliver=deliver, client=client)


def _joined(gate):
    gate.membership.return_value = VerificationResult.allow("telegram_membership")


@pytest.mark.asyncio
async def test_group_channel_is_required_only_for_that_groups_files(gate):
    plain = await req_fsub._collect_outstanding_gates(gate.client, USER)  # private search, mini app
    assert plain.result.status is VerificationStatus.PASS
    other = await req_fsub._collect_outstanding_gates(gate.client, USER, -100222)  # group without a channel
    assert other.result.status is VerificationStatus.PASS
    gate.membership.assert_not_awaited()

    grouped = await req_fsub._collect_outstanding_gates(gate.client, USER, GROUP)
    assert grouped.result.status is VerificationStatus.DENY
    assert [(m["label"], m["link"], m["join_request"]) for m in grouped.missing] == [
        ("Group Channel", "https://t.me/+grp", False)]
    assert gate.membership.await_args.args[1:] == (CHANNEL, USER)

    _joined(gate)
    assert (await req_fsub._collect_outstanding_gates(gate.client, USER, GROUP)).result.status is VerificationStatus.PASS


@pytest.mark.asyncio
async def test_join_prompt_keeps_the_group_until_the_file_is_sent(gate):
    prompt = SimpleNamespace(id=PROMPT_ID, chat=SimpleNamespace(id=USER))
    event = SimpleNamespace(from_user=SimpleNamespace(id=USER), reply_text=AsyncMock(return_value=prompt))
    assert not await req_fsub.check_verification_gates(gate.client, event, FILE, GROUP)
    data = _callbacks(event.reply_text.await_args.kwargs["reply_markup"])[0]
    assert data == f"vgate_check#{TOKEN}" and len(data.encode()) <= 64  # Telegram's callback limit
    assert gate.store.save_waiting.await_args.args[:2] == (USER, TOKEN)

    message = SimpleNamespace(id=PROMPT_ID, chat=SimpleNamespace(id=USER), delete=AsyncMock(), edit_text=AsyncMock())
    callback = SimpleNamespace(id="q", data=data, from_user=SimpleNamespace(id=USER), message=message)
    await req_fsub.vgate_check_callback(gate.client, callback)  # "Continue" without joining
    gate.deliver.assert_not_awaited()
    assert _callbacks(message.edit_text.await_args.kwargs["reply_markup"])[0] == data

    _joined(gate)
    await req_fsub.vgate_check_callback(gate.client, callback)
    assert gate.deliver.await_args.kwargs["file_obj_id"] == FILE


@pytest.mark.asyncio
async def test_request_to_join_group_channel_works_like_a_global_gate(gate, monkeypatch):
    gate.channel["join_request"] = True
    denied = await req_fsub._collect_outstanding_gates(gate.client, USER, GROUP)
    # The stored direct link is replaced by a request link, saved on the group.
    assert [(m["link"], m["join_request"]) for m in denied.missing] == [("https://t.me/+req", True)]
    assert gate.client.create_chat_invite_link.await_args.kwargs["creates_join_request"] is True
    gate.db.update_group.assert_awaited_once_with(GROUP, {"settings.gate_channel.link": "https://t.me/+req"})

    # The join request for a group's channel is recorded like a global gate's.
    record = AsyncMock(return_value=True)
    lookup = AsyncMock(return_value=True)
    monkeypatch.setattr(join_request, "db", SimpleNamespace(
        get_config=AsyncMock(return_value={}), is_group_request_channel=lookup))
    monkeypatch.setattr(join_request, "_record_with_retry", record)
    monkeypatch.setattr(join_request, "_wait_until_ready", AsyncMock(return_value=True))
    request = SimpleNamespace(from_user=SimpleNamespace(id=USER), chat=SimpleNamespace(id=CHANNEL, username=None))
    await join_request.on_chat_join_request(gate.client, request)  # recorded, but not yet in the store
    record.assert_awaited_once_with(USER, str(CHANNEL))
    gate.deliver.assert_not_awaited()

    # With the request on record the waiting file follows, as the plain file id.
    gate.store.pending_channels.return_value = {str(CHANNEL)}
    await join_request.on_chat_join_request(gate.client, request)
    assert gate.deliver.await_args.kwargs["file_obj_id"] == FILE

    lookup.return_value = False  # a chat no group uses is still ignored
    record.reset_mock()
    await join_request.on_chat_join_request(gate.client, request)
    record.assert_not_awaited()


# ── /settings ─────────────────────────────────────────────────────────────────


def _channel_client(bot_status, user_status=ChatMemberStatus.ADMINISTRATOR, in_channel=ChatMemberStatus.OWNER):
    async def member(chat_id, user_id):
        if chat_id == CHANNEL:
            return SimpleNamespace(status=bot_status if user_id == BOT.id else in_channel)
        return SimpleNamespace(status=user_status)

    chat = SimpleNamespace(id=CHANNEL, title="News <b>", username="news", type=ChatType.CHANNEL)
    return SimpleNamespace(
        me=BOT, get_chat=AsyncMock(return_value=chat), get_chat_member=AsyncMock(side_effect=member))


def _note():
    return AsyncMock(return_value=SimpleNamespace(id=9, chat=SimpleNamespace(id=CHAT)))


def _tap(key, user_id=USER):
    message = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT, title="Chat"), edit_text=AsyncMock(), delete=AsyncMock(), reply_text=_note())
    return SimpleNamespace(
        data=f"gset:{key}", message=message, from_user=SimpleNamespace(id=user_id), answer=AsyncMock(), id="1")


def _answer(text=None, user_id=USER, **extra):
    return SimpleNamespace(
        text=text, chat=SimpleNamespace(id=CHAT, title="Chat"), sender_chat=None,
        from_user=SimpleNamespace(id=user_id), reply_text=_note(), **extra)


@pytest.fixture
def group(monkeypatch):
    document = {"title": "Chat", "settings": {"search_mode": "mention"}}

    async def update(_id, fields):
        for path, value in fields.items():
            document["settings"][path.split(".")[1]] = value

    monkeypatch.setattr(group_settings.db, "get_group", AsyncMock(side_effect=lambda _id: document), raising=False)
    monkeypatch.setattr(group_settings.db, "update_group", update, raising=False)
    monkeypatch.setattr(group_settings.db, "schedule_deletion", AsyncMock(), raising=False)
    return document


@pytest.mark.asyncio
async def test_channel_is_saved_only_when_the_bot_is_admin_there(group):
    member_tap = _tap("gate")
    await group_settings.group_settings_tap(
        _channel_client(ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER), member_tap)
    assert not group_settings._awaiting_channel  # only group admins are asked
    assert member_tap.answer.await_args.kwargs.get("show_alert")

    tap = _tap("gate")
    await group_settings.group_settings_tap(_channel_client(ChatMemberStatus.ADMINISTRATOR), tap)
    assert "Group join channel" in tap.message.reply_text.await_args.args[0]

    with pytest.raises(ContinuePropagation):  # someone else's message stays a normal message
        await group_settings.group_gate_input(_channel_client(ChatMemberStatus.ADMINISTRATOR), _answer("@news", 8))

    rejected = _answer("@news")
    with pytest.raises(StopPropagation):
        await group_settings.group_gate_input(_channel_client(ChatMemberStatus.MEMBER), rejected)
    assert "administrator" in rejected.reply_text.await_args.args[0]
    assert "gate_channel" not in group["settings"] and CHAT in group_settings._awaiting_channel

    forwarded = _answer(forward_origin=SimpleNamespace(chat=SimpleNamespace(id=CHANNEL)))
    client = _channel_client(ChatMemberStatus.ADMINISTRATOR)
    with pytest.raises(StopPropagation):
        await group_settings.group_gate_input(client, forwarded)
    assert client.get_chat_member.await_args.args == (CHANNEL, BOT.id)
    assert group["settings"] == {"search_mode": "mention", "gate_channel": {
        "id": CHANNEL, "title": "News <b>", "link": "https://t.me/news", "join_request": False, "private": False}}
    assert "News &lt;b&gt;" in forwarded.reply_text.await_args.args[0]
    assert not group_settings._awaiting_channel

    with pytest.raises(ContinuePropagation):  # the prompt is over: text is a search again
        await group_settings.group_gate_input(client, _answer("Leo 2023"))


@pytest.mark.asyncio
async def test_group_admin_removes_the_channel_and_a_command_ends_the_prompt(group):
    group["settings"]["gate_channel"] = {"id": CHANNEL, "title": "News", "link": "https://t.me/news"}
    client = _channel_client(ChatMemberStatus.ADMINISTRATOR)
    _text, markup = group_settings.settings_view("Chat", group_settings.group_options(group), "bot")
    assert {"gset:gate", "gset:gate_off"} <= set(_callbacks(markup)) and "gset:gate_mode" not in _callbacks(markup)

    await group_settings.group_settings_tap(client, _tap("gate_off", user_id=8))
    await group_settings.group_settings_tap(client, _tap("gate_off"))
    assert group["settings"] == {"search_mode": "mention", "gate_channel": None}
    assert group_settings.group_options(group)["gate_channel"] is None
    _text, markup = group_settings.settings_view("Chat", group_settings.group_options(group), "bot")
    assert "gset:gate_off" not in _callbacks(markup)

    await group_settings.group_settings_tap(client, _tap("gate"))
    with pytest.raises(ContinuePropagation):
        await group_settings.group_gate_input(client, _answer("/cancel"))
    assert not group_settings._awaiting_channel and group["settings"]["gate_channel"] is None


@pytest.mark.asyncio
async def test_private_channel_switches_between_direct_and_request_links(group):
    group["settings"]["gate_channel"] = {
        "id": CHANNEL, "title": "News", "link": "https://t.me/+direct", "join_request": False, "private": True}
    client = _channel_client(ChatMemberStatus.ADMINISTRATOR)
    client.create_chat_invite_link = AsyncMock(return_value=SimpleNamespace(invite_link="https://t.me/+req"))
    await group_settings.group_settings_tap(client, _tap("gate_mode"))
    assert client.create_chat_invite_link.await_args.kwargs == {"creates_join_request": True}
    assert group["settings"]["gate_channel"] == {
        "id": CHANNEL, "title": "News", "link": "https://t.me/+req", "join_request": True, "private": True}

    client.create_chat_invite_link = AsyncMock(side_effect=RuntimeError("no invite right"))
    await group_settings.group_settings_tap(client, _tap("gate_mode"))
    assert group["settings"]["gate_channel"]["join_request"] is True  # unchanged without a working link


# ── Group Manager (bot admin) ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bot_admin_sees_and_clears_any_groups_channel(monkeypatch):
    document = {"_id": GROUP, "title": "Movies", "settings": {
        "search_mode": "all", "gate_channel": {"id": CHANNEL, "title": "Group Channel"}}}

    async def update(_id, fields):
        for path, value in fields.items():
            document["settings"][path.split(".")[1]] = value

    monkeypatch.setattr(group_manager.db, "get_group", AsyncMock(side_effect=lambda _id: document), raising=False)
    monkeypatch.setattr(group_manager.db, "update_group", update, raising=False)
    group_settings._options_cache[GROUP] = (time.monotonic() + 60, group_settings.group_options(document))

    text, markup = await group_manager._settings_view(GROUP)
    assert f"Group Channel ({CHANNEL})" in text and f"gm_gate_clear#{GROUP}" in _callbacks(markup)

    callback = SimpleNamespace(
        data=f"gm_gate_clear#{GROUP}", message=SimpleNamespace(edit_text=AsyncMock()),
        from_user=SimpleNamespace(id=1), answer=AsyncMock(), id="1")
    await group_manager.gm_gate_clear(None, callback)
    assert document["settings"] == {"search_mode": "all", "gate_channel": None}
    assert GROUP not in group_settings._options_cache  # deliveries stop asking at once
    text, markup = await group_manager._settings_view(GROUP)
    assert "Join channel: `None`" in text and f"gm_gate_clear#{GROUP}" not in _callbacks(markup)
