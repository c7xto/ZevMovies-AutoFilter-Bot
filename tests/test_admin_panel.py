"""Rebuilt /admin panel: nav helper, screen limits, callback safety, gates, channels."""

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pyrogram import ContinuePropagation, StopPropagation
from pyrogram.enums import ButtonStyle, ChatMemberStatus, ChatType
from pyrogram.errors import MessageNotModified

from plugins import access_gates, admin, admin_ui, bulk_indexer, file_manager, group_manager
from plugins.state import get_state, set_state


ADMIN = 4242


def _message(text="panel", chat_id=ADMIN, message_id=10):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        id=message_id,
        text=text,
        caption=None,
        reply_markup=None,
        entities=None,
        edit_text=AsyncMock(),
        reply_text=AsyncMock(),
        delete=AsyncMock(),
    )


def _callback(data="ad:root"):
    return SimpleNamespace(
        id=f"cb-{data}",
        data=data,
        from_user=SimpleNamespace(id=ADMIN),
        message=_message(),
        answer=AsyncMock(),
    )


def _client():
    client = SimpleNamespace(
        me=SimpleNamespace(id=777),
        edit_message_text=AsyncMock(),
        send_message=AsyncMock(return_value=SimpleNamespace(id=99, delete=AsyncMock())),
        delete_messages=AsyncMock(),
        get_chat=AsyncMock(),
        get_chat_member=AsyncMock(),
        create_chat_invite_link=AsyncMock(),
    )
    return client


LIVE_TIMED_GATE = {
    "key": access_gates.gate_key(-1001234567890, "timed"),
    "id": -1001234567890,
    "label": "Timed Channel 1",
    "link": "https://t.me/+abcdefghijk",
    "mode": "timed",
    "interval_seconds": 24 * 3600,
    "enabled": True,
    "source": "request_fsub",
    "join_request": True,
}


def _config(**extra):
    config = {
        "_id": "bot_config",
        "db_channels": [-1001111111111, -1002222222222],
        "update_channel_id": -1003333333333,
        "update_channel": "https://t.me/newreleases",
        "request_channel_id": 0,
        "log_channel": -1004444444444,
        "main_group": "https://t.me/requestgroup",
        "auto_delete_time": 600,
        "access_gates": [dict(LIVE_TIMED_GATE)],
        "access_gates_schema_version": 2,
    }
    config.update(extra)
    return config


class FakeDb:
    """Just enough of database.db.db for the admin screens."""

    def __init__(self, config=None):
        self.config = config or _config()
        self.update_config = AsyncMock(side_effect=self._set)
        self.update_config_fields = AsyncMock(side_effect=self._set_many)
        self.add_db_channel = AsyncMock()
        self.remove_db_channel = AsyncMock()
        self.migrate_access_gates = AsyncMock(return_value=0)

    async def _set(self, key, value):
        self.config[key] = value

    async def _set_many(self, values):
        self.config.update(values)

    async def get_config(self):
        return self.config

    async def get_total_files(self):
        return 1234

    async def get_group_count(self):
        return 3


@pytest.fixture
def fake_db(monkeypatch):
    fake = FakeDb()
    monkeypatch.setattr(admin, "db", fake)
    monkeypatch.setenv("DATABASE_CHANNEL_ID", "0")
    monkeypatch.delenv("MAIN_CHANNEL_LINK", raising=False)
    return fake


def _rows(markup):
    return markup.inline_keyboard


def _all_callbacks(markup):
    return [b.callback_data for row in _rows(markup) for b in row if b.callback_data is not None]


# ── nav helper ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_nav_answers_once_and_edits_in_place():
    callback = _callback()
    await admin_ui.nav(callback, "hello", None, toast="Saved")
    await admin_ui.nav(callback, "hello again", None, toast="Ignored")
    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.args[0] == "Saved"
    assert callback.message.edit_text.await_count == 2
    callback.message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_nav_swallows_not_modified_without_a_duplicate_panel():
    callback = _callback()
    callback.message.edit_text = AsyncMock(side_effect=MessageNotModified())
    await admin_ui.nav(callback, "same", None)
    callback.message.reply_text.assert_not_awaited()
    callback.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_nav_sends_one_new_panel_when_edit_is_impossible():
    callback = _callback()
    callback.message.edit_text = AsyncMock(side_effect=RuntimeError("media message"))
    await admin_ui.nav(callback, "panel", None)
    callback.message.reply_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_router_answers_each_tap_exactly_once(fake_db):
    callback = _callback("ad:sys:maint")
    await admin.admin_router(_client(), callback)
    callback.answer.assert_awaited_once()
    assert fake_db.config["maintenance_mode"] is True
    assert "Maintenance is ON" in callback.message.edit_text.await_args.args[0]


def test_back_is_blue_next_is_green_others_plain():
    assert admin_ui.back_btn(admin_ui.ROOT).style == ButtonStyle.PRIMARY
    assert admin_ui.next_btn("Next ▶", "x").style == ButtonStyle.SUCCESS
    assert admin_ui.btn("Plain", "x").style == ButtonStyle.DEFAULT


# ── screen structure ──────────────────────────────────────────────────────────

_LIST_ITEM = re.compile(r"^ad:(src:-?\d+|gt:k:[0-9a-f]+|ch:(src|rel|inbox|log|grp|main))$")


async def _screens():
    gate_key = LIVE_TIMED_GATE["key"]
    views = {
        "root": (await admin.get_admin_menu_data(), None),
        "channels": (await admin.channels_view(), admin_ui.ROOT),
        "gates": (await admin.gates_view(), admin_ui.ROOT),
        "library": (await admin.library_view(), admin_ui.ROOT),
        "look": (await admin.look_view(), admin_ui.ROOT),
        "groups": (await admin.groups_view(), admin_ui.ROOT),
        "system": (await admin.system_view(), admin_ui.ROOT),
        "sources": (await admin.sources_view(), admin_ui.CHANNELS),
        "source": (await admin.source_view(-1001111111111), "ad:ch:src"),
        "gate": (await admin.gate_view(gate_key), admin_ui.GATES),
        "group-mode": (await admin.group_mode_confirm_view(), admin_ui.GROUPS),
    }
    for role in ("rel", "inbox", "log", "grp", "main"):
        views[f"role-{role}"] = (await admin.role_view(role), admin_ui.CHANNELS)
    return views


@pytest.mark.asyncio
async def test_every_screen_has_at_most_six_rows_and_a_back_to_its_parent(fake_db):
    for name, ((_text, markup), parent) in (await _screens()).items():
        *body, last_row = _rows(markup)
        rows = [row for row in body if not all(_LIST_ITEM.match(b.callback_data or "") for b in row)]
        rows.append(last_row)
        assert len(rows) <= 6, name
        if parent is None:
            assert rows[-1][0].callback_data == "close_data", name
            continue
        last = rows[-1]
        assert len(last) == 1 and last[0].callback_data == parent, name
        assert last[0].style == ButtonStyle.PRIMARY, name


@pytest.mark.asyncio
async def test_root_has_the_six_sections_and_close(fake_db):
    _text, markup = await admin.get_admin_menu_data()
    assert _all_callbacks(markup) == [
        admin_ui.CHANNELS, admin_ui.GATES, admin_ui.LIBRARY, admin_ui.LOOK,
        admin_ui.GROUPS, admin_ui.SYSTEM, "close_data",
    ]


@pytest.mark.asyncio
async def test_all_admin_callback_data_fits_64_bytes(fake_db):
    fake_db.config["access_gates"].append(
        access_gates.new_gate(-1009999999999999, "https://t.me/x_channel", "X" * 80, "required")
    )
    fake_db.config["db_channels"].append(-1009999999999999)
    for name, ((_text, markup), _parent) in (await _screens()).items():
        for data in _all_callbacks(markup):
            assert len(data.encode("utf-8")) <= 64, (name, data)
    long_key = fake_db.config["access_gates"][-1]["key"]
    for action in ("mode", "iv", "rm", "rmy"):
        assert len(f"ad:gt:k:{long_key}:{action}".encode()) <= 64
    with pytest.raises(ValueError):
        admin_ui.btn("too long", "ad:" + "x" * 70)


@pytest.mark.asyncio
async def test_channels_list_marks_each_role(fake_db):
    text, markup = await admin.channels_view()
    labels = [b.text for row in _rows(markup) for b in row]
    assert "✅ 📥 Sources" in labels
    assert "⚪ 🎫 Request Inbox" in labels  # unset, falls back to Log
    assert "⚪ 🎬 Main channel link" in labels


@pytest.mark.asyncio
async def test_auto_delete_prompt_shows_the_real_current_value(fake_db):
    callback = _callback("ad:look:autodel")
    await admin.admin_router(_client(), callback)
    assert "Current: <code>10</code> minutes" in callback.message.edit_text.await_args.args[0]


@pytest.mark.asyncio
async def test_whitelist_mode_switch_needs_a_confirm(fake_db):
    callback = _callback("ad:grp:mode")
    await admin.admin_router(_client(), callback)
    assert "group_whitelist_mode" not in fake_db.config
    assert "ad:grp:mode:y" in _all_callbacks(callback.message.edit_text.await_args.kwargs["reply_markup"])
    confirm = _callback("ad:grp:mode:y")
    await admin.admin_router(_client(), confirm)
    assert fake_db.config["group_whitelist_mode"] == "whitelist"


# ── legacy callbacks ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_old_callback_names_open_the_new_screens(fake_db):
    pattern = re.compile(admin._LEGACY_PATTERN)
    for old in [*admin.LEGACY_ROUTES, "fm_migrate_confirm#1#2", "fm_dupe_review#abc", "edit_somethingelse"]:
        assert pattern.match(old), old
        assert admin.legacy_target(old).startswith("ad:"), old
    # Live handlers in other modules must not be shadowed by the alias regex.
    for live in ("fm_search", "fm_bulkconfirm#ab12cd34", "gm_find", "gm_view_settings#-100", "live_status"):
        assert not pattern.match(live), live
    callback = _callback("releases_channel_clear")
    await admin.legacy_admin_callback(_client(), callback)
    assert fake_db.config["update_channel_id"] == -1003333333333  # never acts, only shows
    assert "New Releases" in callback.message.edit_text.await_args.args[0]


@pytest.mark.asyncio
async def test_unanswered_admin_tap_lands_on_root(fake_db):
    callback = _callback("fm_removed_long_ago")
    await admin.unanswered_admin_tap(_client(), callback)
    callback.answer.assert_awaited_once()
    assert "Control Center" in callback.message.edit_text.await_args.args[0]
    answered = _callback("fm_search")
    answered._hub_answered = True
    await admin.unanswered_admin_tap(_client(), answered)
    answered.message.edit_text.assert_not_awaited()


# ── input catchers ignore bot commands ────────────────────────────────────────


def _admin_message(text, **extra):
    message = _message(text)
    message.from_user = SimpleNamespace(id=ADMIN)
    message.forward_origin = None
    message.forward_date = None
    message.forward_from_chat = None
    message.chat_shared = None
    for key, value in extra.items():
        setattr(message, key, value)
    return message


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/stats", "/help", "/update", "/weekly", "/filesearch x", "/release_match a b"])
async def test_input_catchers_ignore_every_bot_command(fake_db, command):
    for handler, state in (
        (admin.catch_admin_input, "ad_link:grp"),
        (admin.catch_admin_input, "ad_look:welcome"),
        (file_manager.fm_input_handler, "fm_bulkdelete"),
        (group_manager.gm_input_handler, "gm_find"),
    ):
        await set_state(ADMIN, state)
        with pytest.raises(ContinuePropagation):
            await handler(_client(), _admin_message(command))
        assert await get_state(ADMIN) == state
    fake_db.update_config.assert_not_awaited()


# ── pattern cleanup ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pattern_cleanup_keeps_user_text_out_of_callback_data(monkeypatch):
    fake = SimpleNamespace(
        count_by_pattern=AsyncMock(return_value=7),
        purge_by_pattern=AsyncMock(return_value=7),
        sample_names_by_pattern=AsyncMock(return_value=["Leo <1>.mkv"]),
    )
    monkeypatch.setattr(file_manager, "db", fake)
    user_text = "Leo #2023 (Tamil) .* | everything"
    await set_state(ADMIN, "fm_bulkdelete", prompt_chat_id=ADMIN, prompt_message_id=10, return_text="x")
    client = _client()
    with pytest.raises(StopPropagation):
        await file_manager.fm_input_handler(client, _admin_message(user_text))
    markup = client.edit_message_text.await_args.kwargs["reply_markup"]
    data = [d for d in _all_callbacks(markup) if d.startswith("fm_bulkconfirm#")]
    assert len(data) == 1 and re.fullmatch(r"fm_bulkconfirm#[0-9a-f]{8}", data[0])
    assert user_text not in data[0] and "Leo" not in data[0]
    escaped = re.escape(user_text)
    fake.count_by_pattern.assert_awaited_with(escaped)

    callback = _callback(data[0])
    await file_manager.fm_bulk_confirm(client, callback)
    fake.purge_by_pattern.assert_awaited_once_with(escaped)  # exactly the previewed, escaped pattern
    callback.answer.assert_awaited_once()

    # The preview id is single-use: a second tap deletes nothing.
    again = _callback(data[0])
    await file_manager.fm_bulk_confirm(client, again)
    assert fake.purge_by_pattern.await_count == 1
    assert "expired" in again.message.edit_text.await_args.args[0]


@pytest.mark.asyncio
async def test_old_raw_pattern_buttons_never_delete(monkeypatch):
    fake = SimpleNamespace(count_by_pattern=AsyncMock(return_value=99), purge_by_pattern=AsyncMock())
    monkeypatch.setattr(file_manager, "db", fake)
    await file_manager.fm_bulk_confirm(_client(), _callback("fm_bulkconfirm#cam|predvd"))
    fake.purge_by_pattern.assert_not_awaited()


@pytest.mark.asyncio
async def test_pattern_cleanup_re_previews_when_more_files_match(monkeypatch):
    fake = SimpleNamespace(
        count_by_pattern=AsyncMock(return_value=50),
        purge_by_pattern=AsyncMock(),
        sample_names_by_pattern=AsyncMock(return_value=["Leo <1>.mkv"]),
    )
    monkeypatch.setattr(file_manager, "db", fake)
    key = await file_manager.store_pattern(ADMIN, "hdcam", "HDCAM", 5)
    callback = _callback(f"fm_bulkconfirm#{key}")
    await file_manager.fm_bulk_confirm(_client(), callback)
    fake.purge_by_pattern.assert_not_awaited()
    assert "Leo &lt;1&gt;.mkv" in callback.message.edit_text.await_args.args[0]
    assert "Delete 50 files" in str(callback.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard)


# ── access gates: migration and direct edits ──────────────────────────────────


class FakeConfigCollection:
    def __init__(self, document):
        self.document = document

    async def find_one(self, query):
        return dict(self.document) if self.document is not None else None

    async def update_one(self, query, update, **kwargs):
        if self.document is None:
            self.document = {"_id": "bot_config"}
        self.document.update(update.get("$set", {}))
        return SimpleNamespace(modified_count=1)


def _database(document):
    from database.db import Database

    database = Database.__new__(Database)
    database.config_col = FakeConfigCollection(document)
    return database


def _behaviour(gates):
    return [
        (g["key"], g["id"], g["mode"], g["interval_seconds"], g.get("link"), bool(g.get("join_request")))
        for g in gates
    ]


def test_access_gates_migration_round_trip_from_legacy_fields():
    legacy = {
        "_id": "bot_config",
        "fsub_channels": [{"id": -1005, "link": "https://t.me/required_one"}],
        "req_fsub_channels": [{"id": -1001234567890, "link": "https://t.me/+abcdefghijk", "title": "T"}],
        "req_fsub_interval_hours": 12,
        "two_stage_channels": [],
    }
    database = _database(dict(legacy))
    before = access_gates.get_access_gates(legacy)

    assert asyncio.run(database.migrate_access_gates()) == 2
    stored = database.config_col.document
    assert stored["access_gates_schema_version"] == access_gates.CANONICAL_SCHEMA_VERSION
    assert _behaviour(access_gates.get_access_gates(stored)) == _behaviour(before)  # identical for users
    assert asyncio.run(database.migrate_access_gates()) == 0  # one-time

    # Admin edits write access_gates directly...
    gates = access_gates.editable_gates(stored)
    required_key = next(g["key"] for g in gates if g["mode"] == "required")
    stored["access_gates"] = access_gates.remove_gate(gates, required_key)
    # ...and a later legacy write can no longer rebuild them from old fields.
    asyncio.run(database._sync_access_gates_from_legacy())
    assert [g["id"] for g in access_gates.get_access_gates(database.config_col.document)] == [-1001234567890]


def test_version_one_gates_are_adopted_unchanged():
    document = {
        "_id": "bot_config",
        "access_gates": [dict(LIVE_TIMED_GATE)],
        "access_gates_schema_version": 1,
        "req_fsub_channels": [],  # legacy fields disagree; the live list wins
    }
    database = _database(dict(document))
    before = access_gates.get_access_gates(document)
    asyncio.run(database.migrate_access_gates())
    after = access_gates.get_access_gates(database.config_col.document)
    assert after == before
    assert after[0]["key"] == LIVE_TIMED_GATE["key"] and after[0]["join_request"] is True


def test_generated_join_link_reaches_the_canonical_gate():
    database = _database(_config())
    asyncio.run(database._sync_access_gates_from_legacy(-1001234567890, "https://t.me/+newlinkxyz"))
    assert database.config_col.document["access_gates"][0]["link"] == "https://t.me/+newlinkxyz"


def test_restore_resyncs_timed_gate_interval():
    database = _database(_config())
    assert asyncio.run(database.restore_config({"req_fsub_interval_hours": 6}))
    assert database.config_col.document["access_gates"][0]["interval_seconds"] == 6 * 3600


def test_gate_edits_toggle_interval_remove_and_duplicates():
    gates = access_gates.editable_gates(_config())
    key = gates[0]["key"]
    required = access_gates.toggle_gate_mode(gates, key)
    assert required[0]["mode"] == "required" and required[0]["join_request"] is False
    assert required[0]["interval_seconds"] == access_gates.REQUIRED_INTERVAL_SECONDS
    assert required[0]["key"] != key  # users re-verify against the stricter rule
    timed = access_gates.toggle_gate_mode(required, required[0]["key"])
    assert timed[0]["join_request"] is True
    assert access_gates.set_gate_interval(timed, timed[0]["key"], 7200)[0]["interval_seconds"] == 7200
    assert access_gates.remove_gate(timed, timed[0]["key"]) == []
    with pytest.raises(ValueError, match="already"):
        access_gates.add_gate(gates, access_gates.new_gate(-1001234567890, None, "dup", "required"))


@pytest.mark.asyncio
async def test_gate_mode_toggle_writes_access_gates_only(fake_db):
    key = LIVE_TIMED_GATE["key"]
    await admin.admin_router(_client(), _callback(f"ad:gt:k:{key}:mode"))
    written = fake_db.update_config_fields.await_args.args[0]
    assert set(written) == {"access_gates", "access_gates_schema_version"}
    assert written["access_gates"][0]["mode"] == "required"


# ── channel add validation ────────────────────────────────────────────────────


def _chat(chat_type=ChatType.CHANNEL, username="newreleases"):
    return SimpleNamespace(id=-1005555555555, type=chat_type, title="Releases", username=username)


def _member(status=ChatMemberStatus.ADMINISTRATOR, post=True):
    return SimpleNamespace(status=status, privileges=SimpleNamespace(can_post_messages=post))


@pytest.mark.asyncio
async def test_check_channel_requires_channel_admin_and_post_right():
    client = _client()
    client.get_chat.return_value = _chat(ChatType.SUPERGROUP)
    with pytest.raises(admin.ChannelConfigurationError, match="not a channel"):
        await admin.check_channel(client, "@x")
    client.get_chat.return_value = _chat()
    client.get_chat_member.return_value = _member(ChatMemberStatus.MEMBER)
    with pytest.raises(admin.ChannelConfigurationError, match="not an admin"):
        await admin.check_channel(client, "@x")
    client.get_chat_member.return_value = _member(post=False)
    with pytest.raises(admin.ChannelConfigurationError, match="Post Messages"):
        await admin.check_channel(client, "@x", need_post=True)
    verified = await admin.check_channel(client, "@x", need_post=False, want_link=True)
    assert verified.chat_id == -1005555555555 and verified.link == "https://t.me/newreleases"
    client.get_chat_member.return_value = _member(ChatMemberStatus.OWNER, post=False)
    assert (await admin.check_channel(client, "@x", need_post=True)).title == "Releases"


@pytest.mark.asyncio
async def test_forwarded_post_sets_new_releases_and_bulk_indexer_stays_quiet(fake_db):
    client = _client()
    client.get_chat.return_value = _chat()
    client.get_chat_member.return_value = _member()
    await set_state(ADMIN, "ad_ch:rel", prompt_chat_id=ADMIN, prompt_message_id=10, return_text="x")
    forwarded = _admin_message(
        None, forward_origin=SimpleNamespace(chat=SimpleNamespace(id=-1005555555555), message_id=5)
    )

    with patch("plugins.bulk_indexer.db") as indexer_db:
        await bulk_indexer.forward_indexer(client, forwarded)  # guard: prompt is open
        indexer_db.get_index_progress.assert_not_called()

    with pytest.raises(StopPropagation):
        await admin.catch_admin_input(client, forwarded)
    assert fake_db.config["update_channel_id"] == -1005555555555
    assert fake_db.config["update_channel"] == "https://t.me/newreleases"
    assert fake_db.config["release_posts_enabled"] is False
    assert await get_state(ADMIN) is None
    assert "Saved" in client.edit_message_text.await_args.args[2]


@pytest.mark.asyncio
async def test_picked_channel_without_post_right_keeps_prompt_open(fake_db):
    client = _client()
    client.get_chat.return_value = _chat()
    client.get_chat_member.return_value = _member(post=False)
    await set_state(ADMIN, "ad_ch:inbox", prompt_chat_id=ADMIN, prompt_message_id=10, return_text="x")
    picked = _admin_message(None, chat_shared=SimpleNamespace(button_id=3, chat=SimpleNamespace(id=-1005555555555)))
    with pytest.raises(StopPropagation):
        await admin.catch_admin_input(client, picked)
    assert fake_db.config["request_channel_id"] == 0
    assert await get_state(ADMIN) == "ad_ch:inbox"
    assert "Post Messages" in client.edit_message_text.await_args.args[2]


@pytest.mark.asyncio
async def test_forward_outside_a_channel_prompt_still_reaches_bulk_indexer(fake_db):
    forwarded = _admin_message(None, forward_origin=SimpleNamespace(chat=SimpleNamespace(id=-100), message_id=5))
    with pytest.raises(ContinuePropagation):
        await admin.catch_admin_input(_client(), forwarded)


@pytest.mark.asyncio
async def test_request_group_link_must_be_a_telegram_link(fake_db):
    client = _client()
    await set_state(ADMIN, "ad_link:grp", prompt_chat_id=ADMIN, prompt_message_id=10, return_text="x")
    with pytest.raises(StopPropagation):
        await admin.catch_admin_input(client, _admin_message("javascript:alert(1)"))
    assert fake_db.config["main_group"] == "https://t.me/requestgroup"
    assert await get_state(ADMIN) == "ad_link:grp"
    with pytest.raises(StopPropagation):
        await admin.catch_admin_input(client, _admin_message("t.me/MyRequests"))
    assert fake_db.config["main_group"] == "https://t.me/MyRequests"
    for good in ("https://t.me/+AbCdEfGh12", "https://t.me/some_group"):
        assert admin.clean_tme_link(good)
    for bad in ("https://evil.com/t.me/x", "http://t.me/x", "hello", "https://t.me/a b"):
        assert admin.clean_tme_link(bad) is None


@pytest.mark.asyncio
async def test_set_role_opens_prompt_and_picker(fake_db):
    client = _client()
    callback = _callback("ad:ch:log:set")
    await admin.admin_router(client, callback)
    assert await get_state(ADMIN) == "ad_ch:log"
    keyboard = client.send_message.await_args.kwargs["reply_markup"]
    request = keyboard.keyboard[0][0].request_chat
    assert request.chat_is_channel is True and request.bot_administrator_rights.can_post_messages is True
    # Leaving the prompt removes the picker keyboard message.
    await admin.admin_router(client, _callback("ad:ch"))
    client.delete_messages.assert_awaited_once_with(ADMIN, 99)
    assert await get_state(ADMIN) is None


@pytest.mark.asyncio
async def test_restore_resyncs_release_channel_id(fake_db):
    client = _client()
    client.get_chat.return_value = _chat(username="restored")
    client.get_chat_member.return_value = _member()
    note = await admin.resync_release_channel(client, "https://t.me/restored", -1003333333333)
    assert fake_db.config["update_channel_id"] == -1005555555555
    assert "restored channel" in note
    client.get_chat.side_effect = RuntimeError("gone")
    note = await admin.resync_release_channel(client, "https://t.me/gone_channel", -1005555555555)
    assert fake_db.config["update_channel_id"] == 0 and "could not be checked" in note
