"""Quiet groups and /settings, and workers/searches that survive outages. Offline."""

import asyncio
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

asyncio.set_event_loop(asyncio.new_event_loop())

from pymongo.errors import ServerSelectionTimeoutError  # noqa: E402
from pyrogram.enums import ChatMemberStatus  # noqa: E402
from pyrogram.errors import FloodWait  # noqa: E402

from database.db import Database  # noqa: E402
from database.index_policy import RequiredIndexError  # noqa: E402
from plugins import broadcast, bulk_indexer, filter as flt, group_connect, group_settings, task_supervisor  # noqa: E402
from plugins import ui_text, welcome  # noqa: E402
from plugins.file_manager import CAM_PRESET  # noqa: E402
from plugins.workload import WorkloadRejected  # noqa: E402

BOT = SimpleNamespace(username="MyMovieBot", id=1)


@pytest.fixture(autouse=True)
def _fresh_cache():
    group_settings._options_cache.clear()


# ── group options ─────────────────────────────────────────────────────────────


def test_new_groups_are_quiet_and_old_groups_keep_searching():
    assert group_settings.group_options(None)["quiet"]
    assert group_settings.group_options({"settings": {"search_mode": "mention"}})["quiet"]
    for old in ({"settings": {}}, {"title": "Old"}, {"settings": {"auto_delete_time": 60}}):
        options = group_settings.group_options(old)
        assert not options["quiet"] and options["welcome"] and not options["clean_chat"]
    quiet = group_settings.group_options({"settings": {"search_mode": "mention"}})
    assert not quiet["welcome"] and not quiet["clean_service"]


def test_mention_is_removed_from_the_title():
    strip = group_settings.strip_mention
    assert strip("@mymoviebot Leo 2023", "MyMovieBot") == (True, "Leo 2023")
    assert strip("Leo 2023 @MyMovieBot", "MyMovieBot") == (True, "Leo 2023")
    assert strip("@MyMovieBot", "MyMovieBot") == (True, "")
    assert strip("@MyMovieBotX Leo", "MyMovieBot") == (False, "@MyMovieBotX Leo")
    assert strip("good morning all", "MyMovieBot") == (False, "good morning all")


def _message(text):
    reply = SimpleNamespace(id=9, chat=SimpleNamespace(id=-5))
    return SimpleNamespace(
        text=text, id=1, chat=SimpleNamespace(id=-5, title="Chat"), sender_chat=None,
        from_user=SimpleNamespace(id=7, first_name="Ann", mention="Ann"),
        reply_text=AsyncMock(return_value=reply), delete=AsyncMock(),
    )


def _group(monkeypatch, settings, found=None):
    monkeypatch.setattr(group_connect.db, "get_group", AsyncMock(return_value={"settings": settings}), raising=False)
    monkeypatch.setattr(group_connect.db, "is_group_banned", AsyncMock(return_value=False), raising=False)
    monkeypatch.setattr(group_connect.db, "schedule_deletion", AsyncMock(), raising=False)
    monkeypatch.setattr(group_connect.db, "log_missed_search", AsyncMock(return_value=False), raising=False)
    monkeypatch.setattr(group_connect.db, "get_prefix_suggestions", AsyncMock(return_value=["leo 2023"]), raising=False)
    monkeypatch.setattr(group_connect, "authorize_user_action", AsyncMock(
        return_value=SimpleNamespace(allowed=True, config={})))
    monkeypatch.setattr(group_connect, "enforce_search_rate_limits", AsyncMock())
    monkeypatch.setattr(group_connect, "show_search_indicator", AsyncMock(return_value=None))
    monkeypatch.setattr(group_connect, "remove_search_indicator", AsyncMock())
    monkeypatch.setattr(group_connect, "_spawn_group_task", lambda coro, key: coro.close())
    search = AsyncMock(return_value=found or {"results": [], "total": 0, "capped": False})
    monkeypatch.setattr(group_connect, "search_all_results", search)
    return search


@pytest.mark.asyncio
async def test_quiet_group_chat_is_ignored_without_a_database_read_per_message(monkeypatch):
    search = _group(monkeypatch, {"search_mode": "mention"})
    for text in ("hi", "good morning", "watch Leo tonight?"):
        message = _message(text)
        await group_connect.group_search(SimpleNamespace(me=BOT), message)
        message.reply_text.assert_not_awaited()
        message.delete.assert_not_awaited()
    search.assert_not_awaited()
    group_connect.authorize_user_action.assert_not_awaited()
    assert group_connect.db.get_group.await_count == 1


@pytest.mark.asyncio
async def test_mention_searches_and_suggests_close_titles(monkeypatch):
    search = _group(monkeypatch, {"search_mode": "mention"})
    message = _message("@mymoviebot leoo")
    await group_connect.group_search(SimpleNamespace(me=BOT), message)
    search.assert_awaited_once_with("leoo")
    first = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert first.text.startswith("💡") and first.url == "https://t.me/MyMovieBot?start=search_leo_2023"

    empty = _message("@MyMovieBot")
    await group_connect.group_search(SimpleNamespace(me=BOT), empty)
    assert "Type a title" in empty.reply_text.await_args.args[0]
    assert search.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("clean, admin, deleted", [(False, False, False), (True, False, True), (True, True, False)])
async def test_chat_words_are_deleted_only_when_switched_on_and_never_for_admins(monkeypatch, clean, admin, deleted):
    search = _group(monkeypatch, {"search_mode": "all", "clean_chat": clean})
    monkeypatch.setattr(group_connect, "is_group_admin", AsyncMock(return_value=admin))
    message = _message("thanks")
    await group_connect.group_search(SimpleNamespace(me=BOT), message)
    assert bool(message.delete.await_count) is deleted
    search.assert_not_awaited()


@pytest.mark.asyncio
async def test_welcome_and_notices_follow_the_group_switches(monkeypatch):
    monkeypatch.setattr(group_settings.db, "get_group", AsyncMock(
        return_value={"settings": {"search_mode": "mention"}}), raising=False)
    message = _message("")
    await welcome.delete_service_messages(SimpleNamespace(me=BOT), message)
    message.delete.assert_not_awaited()
    client = SimpleNamespace(me=BOT, send_message=AsyncMock())
    update = SimpleNamespace(
        chat=SimpleNamespace(id=-5), old_chat_member=None,
        new_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER, user=SimpleNamespace(id=8)))
    await welcome.welcome_new_member(client, update)
    client.send_message.assert_not_awaited()


# ── /settings ─────────────────────────────────────────────────────────────────


def _settings_client(status):
    return SimpleNamespace(me=BOT, get_chat_member=AsyncMock(return_value=SimpleNamespace(status=status)))


def _tap(key):
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-5, title="A <b> chat"), edit_text=AsyncMock(), delete=AsyncMock())
    return SimpleNamespace(
        data=f"gset:{key}", message=message, from_user=SimpleNamespace(id=7), answer=AsyncMock(), id="1")


@pytest.mark.asyncio
async def test_only_group_admins_can_change_settings(monkeypatch):
    update = AsyncMock()
    monkeypatch.setattr(group_settings.db, "update_group", update, raising=False)
    tap = _tap("quiet")
    await group_settings.group_settings_tap(_settings_client(ChatMemberStatus.MEMBER), tap)
    update.assert_not_awaited()
    assert tap.answer.await_args.kwargs.get("show_alert")
    message = _message("/settings")
    await group_settings.group_settings_cmd(_settings_client(ChatMemberStatus.MEMBER), message)
    message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_settings_taps_save_one_switch_and_keep_the_search_mode(monkeypatch):
    group = {"title": "Old group without settings"}

    async def update(_id, fields):
        for path, value in fields.items():
            group.setdefault("settings", {})[path.split(".")[1]] = value

    monkeypatch.setattr(group_settings.db, "get_group", AsyncMock(side_effect=lambda _id: group), raising=False)
    monkeypatch.setattr(group_settings.db, "update_group", update, raising=False)
    client = _settings_client(ChatMemberStatus.ADMINISTRATOR)

    tap = _tap("welcome")
    await group_settings.group_settings_tap(client, tap)
    assert group["settings"] == {"search_mode": "all", "welcome": False}
    assert "A &lt;b&gt; chat" in tap.message.edit_text.await_args.args[0]
    await group_settings.group_settings_tap(client, _tap("quiet"))
    assert group["settings"]["search_mode"] == "mention"
    seen = []
    for _ in range(len(group_settings.DELETE_CHOICES)):
        await group_settings.group_settings_tap(client, _tap("auto_delete_time"))
        seen.append(group["settings"]["auto_delete_time"])
    assert seen == [120, 300, 600, 1800, 3600, None]


# ── forward protection ────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("on", [False, True])
async def test_files_follow_the_forward_protection_switch(monkeypatch, on):
    sent = SimpleNamespace(id=10, chat=SimpleNamespace(id=5))
    client = SimpleNamespace(
        me=BOT, send_cached_media=AsyncMock(return_value=sent), send_message=AsyncMock(return_value=sent))

    async def call(fn, **_):
        return await fn()

    monkeypatch.setattr(flt, "telegram_call", call)
    monkeypatch.setattr(flt.db, "schedule_deletion", AsyncMock(), raising=False)
    await flt._send_cached_file(
        client, chat_id=5, user_id=7, file_obj_id="a", file_data={"file_id": "F", "file_name": "Leo 2023.mkv"},
        config={"protect_content": on}, route="test")
    assert client.send_cached_media.await_args.kwargs["protect_content"] is on
    assert client.send_message.await_args.args[1] == ui_text.delete_warning(5, on)


# ── CAM cleanup ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name, cam", [
    ("Leo 2023 HDCAM 720p.mkv", True), ("Leo.2023.CAMRip.x264.mkv", True), ("Leo_2023_CAM_Tamil.mkv", True),
    ("Leo 2023 PreDVD.mkv", True), ("Leo [2023] 1XBET.mkv", True),
    ("Scam 1992 S01E01 1080p.mkv", False), ("The Cameraman 1928.mkv", False), ("Camp Rock 2008.mkv", False),
    ("Cam 2018 1080p NF WEB-DL.mkv", False), ("Cam (2018) Cameron 720p.mkv", False), ("Leo 1080p Scam.mkv", False),
])
def test_cam_cleanup_matches_release_tags_only(name, cam):
    assert bool(re.search(CAM_PRESET, name, re.IGNORECASE)) is cam


# ── outages ───────────────────────────────────────────────────────────────────


def _index_db(bad):
    ready = {"a": {"key": [("search_tokens", 1)]}, "b": {"key": [("file_id", 1)], "unique": True}}
    database = Database.__new__(Database)
    database.file_cols = [
        SimpleNamespace(index_information=AsyncMock(
            side_effect=ServerSelectionTimeoutError("down") if i == bad else None, return_value=ready))
        for i in range(3)
    ]
    database.main_db = database.deletion_col = database.deletion_dead_letter_col = None
    database.broadcast_col = database.groups_col = None
    database.registry_col = SimpleNamespace(create_index=AsyncMock(), index_information=AsyncMock(return_value={
        "1": {"key": [("file_id", 1)], "unique": True}, "2": {"key": [("movie_id", 1)]},
        "3": {"key": [("location_pending", 1)]}}))
    for name in ("rate_limits_col", "action_leases_col", "announcement_col"):
        setattr(database, name, SimpleNamespace(create_index=AsyncMock()))
    return database


@pytest.mark.asyncio
async def test_startup_continues_without_an_optional_cluster_but_not_without_the_primary():
    await _index_db(bad=2).ensure_indexes()
    with pytest.raises(RequiredIndexError):
        await _index_db(bad=0).ensure_indexes()


@pytest.mark.asyncio
async def test_worker_runs_again_after_an_error(monkeypatch):
    monkeypatch.setattr(task_supervisor, "WORKER_RESTART_SECONDS", 0)
    worker = AsyncMock(side_effect=[ServerSelectionTimeoutError("down"), "done"])
    assert await task_supervisor.keep_running(worker, "indexer") == "done"
    stopped = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await task_supervisor.keep_running(stopped, "indexer")


@pytest.mark.asyncio
async def test_long_telegram_wait_keeps_the_broadcast_recipient(monkeypatch):
    async def users(_after):
        yield 7

    db = SimpleNamespace(
        get_banned_users=AsyncMock(return_value=[]), iter_user_ids_after=users,
        checkpoint_broadcast=AsyncMock(), retry_broadcast=AsyncMock(),
        claim_due_broadcast=AsyncMock(side_effect=[
            {"_id": 1, "lock_token": "t", "target": "users"}, asyncio.CancelledError]),
    )
    monkeypatch.setattr(broadcast, "db", db)
    monkeypatch.setattr(broadcast, "_edit_broadcast_status", AsyncMock())
    monkeypatch.setattr(broadcast, "_apply_control_if_requested", AsyncMock(return_value=None))
    monkeypatch.setattr(broadcast, "_copy_broadcast", AsyncMock(side_effect=FloodWait(900)))
    with pytest.raises(asyncio.CancelledError):
        await broadcast.run_broadcast_worker(SimpleNamespace())
    db.checkpoint_broadcast.assert_not_awaited()  # nobody is marked failed
    assert db.retry_broadcast.await_args.args[3] == 905
    assert db.retry_broadcast.await_args.kwargs == {"count_attempt": False}


@pytest.mark.asyncio
async def test_long_telegram_wait_resumes_the_index_by_itself(monkeypatch):
    clock = [time.monotonic()]
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    db = SimpleNamespace(
        get_index_task_document=AsyncMock(return_value={"state": "running", "lock_token": "t"}),
        renew_index_task=AsyncMock(return_value=True), release_index_task=AsyncMock(),
        set_index_progress=AsyncMock(), resolve_index_failure=AsyncMock(),
        get_total_files=AsyncMock(return_value=0), save_files_bulk=AsyncMock(),
    )
    monkeypatch.setattr(bulk_indexer, "db", db)
    monkeypatch.setattr(bulk_indexer, "_edit_live_status", AsyncMock())
    monkeypatch.setattr(bulk_indexer, "background_turn", AsyncMock())
    monkeypatch.setattr(bulk_indexer, "_spawn_index_log", lambda coro, *_: coro.close())
    monkeypatch.setattr(bulk_indexer, "asyncio", SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError))
    monkeypatch.setattr(bulk_indexer, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    call = AsyncMock(side_effect=[FloodWait(300), []])
    monkeypatch.setattr(bulk_indexer, "telegram_call", call)
    await bulk_indexer.run_indexer(SimpleNamespace(), SimpleNamespace(edit_text=AsyncMock()), -1, 10, 1, "t")
    assert call.await_count == 2 and 300 <= sum(sleeps) < 320 and max(sleeps) <= 30
    assert db.renew_index_task.await_count >= 10  # the lease is kept while waiting
    assert [c.args[2] for c in db.release_index_task.await_args_list] == ["complete"]


# ── incomplete searches ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_slow_cluster_is_not_reported_or_cached_as_no_results(monkeypatch):
    class Slow:
        def find(self, *_a, **_k):
            raise TimeoutError

    database = Database.__new__(Database)
    database.file_cols = [Slow()]
    database.readable_shard_indices = lambda: [0]
    database.suggest_search_titles = AsyncMock(return_value=[])
    store = SimpleNamespace(get_json=AsyncMock(return_value=None), set_json=AsyncMock())
    monkeypatch.setattr("database.mixins.search.local_state", store)
    data = await database.get_full_search_results("leo")
    assert data["incomplete"] and not data["ranked"]
    store.set_json.assert_not_awaited()

    monkeypatch.setattr(flt.db, "get_full_search_results", AsyncMock(return_value=data), raising=False)
    with pytest.raises(WorkloadRejected):
        await flt.search_all_results("leo")


@pytest.mark.asyncio
async def test_real_no_results_is_still_cached(monkeypatch):
    class Empty:
        def find(self, *_a, **_k):
            return self

        sort = limit = max_time_ms = find

        async def __aiter__(self):
            return
            yield

    database = Database.__new__(Database)
    database.file_cols = [Empty()]
    database.readable_shard_indices = lambda: [0]
    database.mark_shard_reachable = lambda *_: None
    database.suggest_search_titles = AsyncMock(return_value=[])
    store = SimpleNamespace(get_json=AsyncMock(return_value=None), set_json=AsyncMock())
    monkeypatch.setattr("database.mixins.search.local_state", store)
    data = await database.get_full_search_results("leo")
    assert not data["incomplete"]
    store.set_json.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("text, searched", [("/settings@MyMovieBot", False), ("/settings", False), ("leo 2023", True)])
async def test_group_search_handler_leaves_settings_to_its_own_handler(text, searched):
    # Both handlers sit in dispatcher group 0, where the first matching one wins.
    from pyrogram.enums import ChatType
    from pyrogram.types import Chat, Message

    handler = group_connect.group_search.handlers[0][0]
    message = Message(id=1, chat=Chat(id=-5, type=ChatType.SUPERGROUP), text=text)
    assert bool(await handler.filters(SimpleNamespace(me=BOT), message)) is searched
