"""Bugs found in the December 2026 review, each with the case that showed it."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pyrogram.enums import ChatMemberStatus, ChatType

import posters
from database import db as db_module
from database.db import Database
from database.mixins.files import FilesMixin
from database.mixins.shards import ShardsMixin
from database.search_text import normalize_file_name, primary_search_identity, rank_search_results
from database.shard_router import ShardRouter
from database.mixins.search import SearchMixin
from plugins import (
    admin, broadcast, filter as movie_filter, group_connect, group_settings, readiness, req_fsub,
    webapp_jobs, weekly_summary, workload,
)
from tools import moved_bot


@pytest.mark.parametrize("raw, expected", [
    ("@MoviesChannel_Leo_2023_Tamil_1080p.mkv", "Leo 2023 Tamil 1080p mkv"),
    ("www.TamilBlasters.dad_-_Leo_2023_1080p.mkv", "Leo 2023 1080p mkv"),
    ("[www.site.com]-Leo.2023.1080p.mkv", "Leo 2023 1080p mkv"),
    ("TamilMV www.x.com - Leo 2023.mkv", "TamilMV Leo 2023 mkv"),
    ("@Movies_Channel Leo 2023.mkv", "Leo 2023 mkv"),  # as before
    ("Leo.2023.1080p.mkv", "Leo 2023 1080p mkv"),
    ("@OnlyATag.mkv", "@OnlyATag.mkv"),  # nothing else left: kept
])
def test_a_tag_or_site_never_eats_the_title(raw, expected):
    assert normalize_file_name(raw) == expected


@pytest.mark.parametrize("query, name", [
    ("dark s01e02", "Dark S01E02 720p WEB-DL"), ("you s04e08", "You S04E08 1080p"),
    ("you season 4", "You S04E01 1080p"), ("breaking bad s01e02", "Breaking Bad S01E02 720p"),
])
def test_short_series_titles_are_found_with_an_episode(query, name):
    assert rank_search_results(query, [{"_id": "1", "file_name": name, "file_size": 1, "file_id": "x"}], 10)


class _Requests:
    def __init__(self, names):
        self.docs = [{"user_id": i, "movie_name": n.lower(), "original_name": n} for i, n in enumerate(names)]

    def find(self, query):
        import re

        word = re.compile(query["movie_name"]["$regex"], re.IGNORECASE)
        docs = [d for d in self.docs if word.search(d["movie_name"])]

        class Cursor:
            def batch_size(self, _):
                return self

            async def __aiter__(self):
                for doc in docs:
                    yield doc

        return Cursor()


@pytest.mark.parametrize("file_name, told", [
    ("Leo 2023 Malayalam 1080p HDRip mkv", ["Leo", "leo 2023"]),
    ("Breaking Bad S01E01 720p", ["Breaking Bad"]),
])
async def test_only_people_who_asked_for_that_title_are_told(file_name, told):
    database = Database.__new__(Database)
    database.main_db = {"pending_requests": _Requests(
        ["Leo", "leo 2023", "Leo 1998", "Premam malayalam", "Jawan hindi 1080p", "Prison Break", "Breaking Bad", "Leo Das"])}
    assert [r["movie_name"] async for r in database.iter_matching_requests(file_name)] == told


@pytest.mark.parametrize("in_channel, user, ok", [
    (ChatMemberStatus.OWNER, 7, True), (ChatMemberStatus.ADMINISTRATOR, 7, True),
    (ChatMemberStatus.MEMBER, 7, False), (None, 7, False), (ChatMemberStatus.OWNER, None, False),
])
async def test_a_group_join_channel_must_be_the_persons_own(in_channel, user, ok):
    member = AsyncMock(side_effect=None if in_channel else RuntimeError("no"), return_value=SimpleNamespace(status=in_channel))
    client = SimpleNamespace(get_chat=AsyncMock(return_value=SimpleNamespace(id=-100)), get_chat_member=member)
    person = SimpleNamespace(id=user) if user else None
    if ok:
        await group_settings.require_channel_admin(client, -100, person)
        assert member.await_args.args == (-100, user)
    else:
        with pytest.raises(group_settings.ChannelConfigurationError):
            await group_settings.require_channel_admin(client, -100, person)


async def test_a_lost_shard_comes_back_and_expired_cache_entries_go(monkeypatch):
    class Shards(ShardsMixin):
        shard_router = ShardRouter(1)
        dbs, file_cols = [SimpleNamespace(command=AsyncMock())], [None]
        _db_size_cache = {}
        get_db_size = AsyncMock(return_value=10)

    database = Shards()
    database.shard_router.mark_unavailable(0, "AutoReconnect")
    assert database.readable_shard_indices() == []
    ticks = 0

    async def sleep(_):
        nonlocal ticks
        ticks += 1
        if ticks > 11:
            raise asyncio.CancelledError

    purged = MagicMock()
    monkeypatch.setattr("database.mixins.shards.asyncio.sleep", sleep)
    monkeypatch.setattr(database, "purge_caches", purged)
    database.shard_router._health[0].retry_at = 0
    with pytest.raises(asyncio.CancelledError):
        await database.run_upkeep()
    assert database.readable_shard_indices() == [0]
    purged.assert_called_once()


async def test_stopping_between_claim_and_save_releases_the_claims():
    class Files(FilesMixin):
        registry_col = object()
        shard_router = ShardRouter(1)
        dbs = [object()]
        released = []

        async def get_db_size(self, _):
            return 1

        async def _registry_bulk_reserve(self, files):
            return [f["file_id"] for f in files], 0

        async def _release_registry_ids(self, ids, batch_size=500):
            self.released += ids

    async def insert_many(*_a, **_k):
        raise asyncio.CancelledError

    files = Files()
    files.file_cols = [SimpleNamespace(insert_many=insert_many)]
    with pytest.raises(asyncio.CancelledError):
        await files.save_files_bulk([{"file_id": "f1", "file_name": "Leo 2023.mkv"}])
    assert files.released == ["f1"]


@pytest.mark.parametrize("template", ["{filename} {}", "{size.x}", "{nope}", "{"])
def test_a_wrong_caption_template_never_stops_delivery(template):
    caption = movie_filter._build_caption(
        {"file_caption_template": template}, {"file_name": "Leo 2023 1080p mkv", "file_size": 5}, 5, "bot")
    assert caption and admin.caption_template_problem(template)
    assert admin.caption_template_problem("{filename} {size} {quality} {codec} {lang} {username} {delete_minutes}") is None


@pytest.mark.parametrize("chat_type, replies", [(ChatType.PRIVATE, 1), (ChatType.SUPERGROUP, 0), (ChatType.CHANNEL, 0)])
async def test_the_starting_notice_is_only_for_private_chats(monkeypatch, chat_type, replies):
    monkeypatch.setattr(readiness, "is_ready", lambda: False)
    reply = AsyncMock()
    monkeypatch.setattr(readiness, "telegram_call", AsyncMock(side_effect=lambda call, **_k: call()))
    message = SimpleNamespace(chat=SimpleNamespace(id=1, type=chat_type), id=2, outgoing=False, from_user=None,
                              reply_text=reply, stop_propagation=MagicMock())
    await readiness.readiness_message_gate(SimpleNamespace(me=SimpleNamespace(id=9)), message)
    assert reply.call_count == replies
    message.stop_propagation.assert_called()


@pytest.mark.parametrize("mentioned, replies", [(True, 1), (False, 0)])
async def test_group_limits_are_explained_only_to_who_asked(monkeypatch, mentioned, replies):
    deletion = AsyncMock()
    monkeypatch.setattr(group_connect.db, "schedule_deletion", deletion, raising=False)
    message = SimpleNamespace(reply_text=AsyncMock(return_value=SimpleNamespace(id=1, chat=SimpleNamespace(id=2))))
    await group_connect._rejected(message, mentioned, workload.WorkloadRejected("slow down"))
    assert message.reply_text.await_count == deletion.await_count == replies


async def test_an_old_preview_never_sends_the_newer_message(monkeypatch):
    sent = []
    monkeypatch.setattr(broadcast, "answer_callback_safely", AsyncMock())
    monkeypatch.setattr(broadcast.db, "enqueue_broadcast", AsyncMock(side_effect=lambda **k: sent.append(k["source_message_id"])), raising=False)
    base = {"source_chat_id": 1, "do_pin": False, "do_del": False, "delay_seconds": 0, "target": "users", "user_count": 1, "group_count": 0}
    for preview, source in ((10, 100), (20, 200)):
        await broadcast.local_state.set_json("broadcast-preview", f"5:{preview}", {**base, "source_message_id": source}, ttl=60)
    callback = SimpleNamespace(message=SimpleNamespace(id=10, chat=SimpleNamespace(id=5), edit_text=AsyncMock()), from_user=SimpleNamespace(id=1))
    await broadcast.bc_confirm(None, callback)
    assert sent == [100]


async def test_a_message_that_fails_for_everybody_pauses_the_broadcast(monkeypatch):
    control = AsyncMock()
    monkeypatch.setattr(broadcast.db, "request_broadcast_control", control, raising=False)
    job = {"_id": 1}
    for _ in range(broadcast.MAX_FAILURES_IN_A_ROW - 1):
        await broadcast._pause_if_everything_fails(job, "failed_user", ValueError())
    await broadcast._pause_if_everything_fails(job, "sent_user", None)
    control.assert_not_awaited()
    for _ in range(broadcast.MAX_FAILURES_IN_A_ROW):
        await broadcast._pause_if_everything_fails(job, "failed_user", ValueError())
    control.assert_awaited_once_with(1, "pause")


async def test_the_spelling_list_takes_new_titles_when_it_is_full(monkeypatch, tmp_path):
    monkeypatch.setattr(db_module, "_SEARCH_CATALOG_PATH", tmp_path / "titles.gz")
    monkeypatch.setattr(db_module, "MAX_SEARCH_CATALOG_TITLES", 3)
    monkeypatch.setattr(db_module, "_SEARCH_TITLE_CATALOG", ["old one", "old two", "old three"])

    class Cursor:
        def sort(self, *order):
            assert order == ("_id", -1)
            return self

        def batch_size(self, _):
            return self

        async def __aiter__(self):
            for name in ("Brand New Film 2026 1080p", "Second Film 2026"):
                yield {"file_name": name}

    database = Database.__new__(Database)
    database._catalog_worker_semaphore = asyncio.Semaphore(1)
    database._catalog_building = False
    database.readable_shard_indices = lambda: [0]
    database.file_cols = [SimpleNamespace(find=lambda *_a: Cursor())]
    await database.ensure_search_catalog(force=True)
    assert "brand new film" in db_module._SEARCH_TITLE_CATALOG
    assert "old one" not in db_module._SEARCH_TITLE_CATALOG


async def test_a_lost_log_message_leaves_a_trace(monkeypatch, caplog):
    monkeypatch.setattr(movie_filter.db, "get_config", AsyncMock(return_value={"log_channel": -1}), raising=False)
    with caplog.at_level(logging.WARNING):
        await movie_filter.send_smart_log(SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError)), "x")
        monkeypatch.setattr(movie_filter.db, "get_config", AsyncMock(return_value={}), raising=False)
        await movie_filter.send_smart_log(None, "x")
    assert len([r for r in caplog.records if "Log message not sent" in r.message]) == 2


async def test_files_are_never_sent_into_a_group(monkeypatch):
    monkeypatch.setattr(movie_filter, "answer_callback_safely", AsyncMock())
    get_file = AsyncMock()
    monkeypatch.setattr(movie_filter.db, "get_file", get_file, raising=False)
    callback = SimpleNamespace(data="sendfile#" + "a" * 24, from_user=SimpleNamespace(id=1),
                               message=SimpleNamespace(chat=SimpleNamespace(id=-100, type=ChatType.SUPERGROUP)))
    await movie_filter.send_movie_file(None, callback)
    get_file.assert_not_awaited()


async def test_a_source_that_is_down_is_not_remembered_as_no_poster(monkeypatch):
    monkeypatch.setattr(posters, "_cache", {})
    monkeypatch.setattr(posters, "SOURCES", [("down", AsyncMock(side_effect=RuntimeError))])
    parsed = {"identity": "x", "title": "X", "year": None}
    assert await posters.find_details(parsed) == {} and posters._cache == {}


def test_request_identity_is_the_title():
    assert primary_search_identity("Leo 2023 Malayalam 1080p HDRip mkv") == "leo"


async def test_a_search_with_a_silent_shard_is_marked_incomplete():
    class Search(SearchMixin):
        file_cols = [SimpleNamespace(count_documents=AsyncMock(side_effect=RuntimeError))]
        get_search_page = AsyncMock(return_value={"results": [{"_id": 1, "file_name": "Leo 2023"}], "tokens": ["leo"]})

        def readable_shard_indices(self):
            return [0]

        def unavailable_shards(self):
            return []

    assert (await Search().get_full_search_results("leo"))["incomplete"] is True


def test_a_partial_weekly_summary_says_so():
    assert "could not be read" in weekly_summary._with_note("Users: n/a")
    assert weekly_summary._with_note("Users: 5") == "Users: 5"


async def test_the_same_channel_is_asked_for_once(monkeypatch):
    monkeypatch.setattr(req_fsub, "_lookups", {})
    client = SimpleNamespace(get_chat=AsyncMock(return_value=SimpleNamespace(title="News")))
    assert [await req_fsub._channel_display_name(client, -100) for _ in range(3)] == ["News"] * 3
    client.get_chat.assert_awaited_once()


async def test_moved_reminders_stop_after_ten(monkeypatch):
    monkeypatch.setattr(moved_bot, "collect_recipients", AsyncMock(return_value=([5], [])))
    monkeypatch.setattr(moved_bot, "moved_users", AsyncMock(return_value=set()))
    monkeypatch.setattr(moved_bot, "user_started", AsyncMock(return_value=False))
    client = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(id=1)), delete_messages=AsyncMock())
    state = {}
    for _ in range(12):
        state["round"] = []
        summary = await moved_bot.remind_round(
            client, None, None, state, "text", None, SimpleNamespace(username="new"), "1", sleep=AsyncMock())
    assert client.send_message.await_count == moved_bot.REMINDERS_MAX == 10
    assert summary["limit"] == 1 and client.delete_messages.await_count == 9


async def test_an_interrupted_mini_app_send_is_reported_to_the_worker():
    class Jobs:
        def __init__(self):
            self.docs = [{"_id": 1, "user_id": 7, "attempts": webapp_jobs.MAX_ATTEMPTS}]
            self.update_many = AsyncMock()

        async def find_one_and_update(self, *_a, **_k):
            return self.docs.pop() if self.docs else None

    assert [job["user_id"] for job in await webapp_jobs.requeue_stale(Jobs())] == [7]
