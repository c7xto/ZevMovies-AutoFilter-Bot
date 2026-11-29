import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram.errors import InviteHashExpired

from database.db import Database, search_tokens_for_name
from database.local_state import LocalState
from plugins import filter as flt


def bare_database():
    database = Database.__new__(Database)
    database.registry_col = object()
    database._file_count_cache = (0.0, 0)
    return database


@pytest.mark.asyncio
async def test_trailing_filler_word_is_dropped_by_the_title_retry():
    database = bare_database()
    hit = {"file_id": "a", "file_name": "Leo 2023 1080p mkv", "file_size": 1}
    database._indexed_token_search = AsyncMock(side_effect=[([], None), ([hit], None)])
    page = await database._get_search_page_uncached("leo movie", 40)
    assert database._indexed_token_search.await_args_list[0].args[0] == [["leo", "movie"]]
    assert database._indexed_token_search.await_args_list[1].args[0] == [["leo"]]
    assert page["results"]


def test_query_tokens_do_not_split_episodes_but_stored_tokens_do():
    assert search_tokens_for_name("breaking bad s01e02") == ["breaking", "bad", "s01e02"]
    stored = search_tokens_for_name("breaking bad s01e02", stored=True)
    assert {"s01e02", "s01", "e02"} <= set(stored)


def test_split_episode_tokens_survive_the_cap_for_long_names():
    name = " ".join(f"w{i}" for i in range(31)) + " s01e02"
    assert {"s01", "e02"} <= set(search_tokens_for_name(name, stored=True))


@pytest.mark.asyncio
async def test_interrupted_registry_rebuild_blocks_startup():
    database = bare_database()
    database.registry_col = SimpleNamespace(count_documents=AsyncMock(return_value=5))
    checkpoints = SimpleNamespace(find_one=AsyncMock(return_value={"_id": "rebuild_registry_v1"}))
    database.main_db = {"_migration_checkpoints": checkpoints}
    assert await database.registry_needs_migration() is True
    checkpoints.find_one.assert_awaited_once()
    checkpoints.find_one = AsyncMock(return_value=None)
    assert await database.registry_needs_migration() is False


@pytest.mark.parametrize("name", ["Show S02EP03", "Show S03Episode04"])
def test_season_parses_with_ep_and_episode_words(name):
    season = int(name.split("S0")[1][0])
    assert flt._series_sort_key({"file_name": name})[2] == season


def test_series_detection_guards_tags_and_accepts_nxnn():
    assert not flt._is_series("[S4U] Leo 2023")
    assert flt._is_series("Breaking Bad 1x04")
    assert not flt._is_series("Movie 1920x1080")


def test_series_sort_ignores_nxnn_and_year_in_show_key():
    names = ["Breaking Bad S01E05", "Breaking Bad 1x04", "Breaking Bad S01E03"]
    ordered = flt._sort_results([{"file_name": n, "file_size": i + 1} for i, n in enumerate(names)])
    assert [f["file_name"] for f in ordered] == [names[2], names[1], names[0]]
    names = ["Money Heist 2017 S01E02", "Money Heist S01E03", "Money Heist S01E01"]
    ordered = flt._sort_results([{"file_name": n, "file_size": i + 1} for i, n in enumerate(names)])
    assert [f["file_name"] for f in ordered] == [names[2], names[0], names[1]]


def test_request_word_titles_are_kept():
    assert flt.clean_query("bro daddy") == "bro daddy"
    assert flt.clean_query("bro") == "bro"
    assert flt.clean_query("pls send me the movie leo") == "leo"
    assert flt.clean_query("pls send") == "pls send"


def test_local_state_sweep_evicts_expired_and_caps():
    state = LocalState()
    now = time.time()
    state._memory["old"] = (now - 1, "1")
    for i in range(5):
        state._memory[f"k{i}"] = (now + 100 + i, "1")
    assert state.sweep(max_entries=3) == 3
    assert set(state._memory) == {"k2", "k3", "k4"}


@pytest.mark.asyncio
async def test_deep_link_cap_uses_largest_group_override(monkeypatch):
    from plugins import start

    seen = {}
    monkeypatch.setattr(start, "enforce_user_action", AsyncMock(
        return_value=SimpleNamespace(allowed=True, config={"auto_delete_time": 300})))
    monkeypatch.setattr(start.db, "get_file", AsyncMock(return_value={"file_name": "x"}))
    monkeypatch.setattr(start.db, "groups_col", SimpleNamespace(find_one=AsyncMock(
        return_value={"settings": {"auto_delete_time": 1800}})), raising=False)
    monkeypatch.setattr("plugins.req_fsub.check_verification_gates", AsyncMock(return_value=True))

    async def fake_deliver(*args, config, **kwargs):
        seen["delete"] = config["auto_delete_time"]

    monkeypatch.setattr("plugins.filter.deliver_cached_file", fake_deliver)
    message = SimpleNamespace(chat=SimpleNamespace(id=1), from_user=SimpleNamespace(id=2))
    await start._handle_file_link(None, message, "abc", delete_seconds_override=1800)
    assert seen["delete"] == 1800
    await start._handle_file_link(None, message, "abc", delete_seconds_override=3600)
    assert seen["delete"] == 1800


@pytest.mark.asyncio
async def test_readiness_gate_leaves_group_pagination_unanswered(monkeypatch):
    from plugins import readiness

    ack = AsyncMock()
    monkeypatch.setattr(readiness, "answer_callback_safely", ack)
    monkeypatch.setattr(readiness, "is_ready", lambda: True)
    callback = SimpleNamespace(id="g1", data="grppage#abc#1", stop_propagation=lambda: None)
    await readiness.readiness_callback_gate(None, callback)
    ack.assert_not_awaited()
    other = SimpleNamespace(id="g2", data="other", stop_propagation=lambda: None)
    await readiness.readiness_callback_gate(None, other)
    ack.assert_awaited_once()


@pytest.mark.asyncio
async def test_group_pagination_shows_expired_session_alert(monkeypatch):
    from plugins import group_connect

    monkeypatch.setattr("plugins.access_policy.authorize_user_action", AsyncMock(
        return_value=SimpleNamespace(allowed=True)))
    monkeypatch.setattr(group_connect.db, "get_search", AsyncMock(return_value=None))
    callback = SimpleNamespace(
        id="g3", data="grppage#abc#1", from_user=SimpleNamespace(id=1), answer=AsyncMock(),
        message=SimpleNamespace()
    )
    await group_connect.handle_group_pagination(None, callback)
    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
async def test_invite_check_regenerates_only_on_definitive_errors():
    from plugins.req_fsub import _invite_link_is_dead

    dead = SimpleNamespace(get_chat_invite_link=AsyncMock(side_effect=InviteHashExpired()))
    flaky = SimpleNamespace(get_chat_invite_link=AsyncMock(side_effect=ConnectionError()))
    assert await _invite_link_is_dead(dead, "-100123", "https://t.me/+x") is True
    assert await _invite_link_is_dead(flaky, "-100123", "https://t.me/+x") is False
