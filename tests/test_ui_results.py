"""Stream 2 (results + delivery): uncapped totals, paging, GET FILE follow-up,
expired buttons and group clean-up."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

asyncio.set_event_loop(asyncio.new_event_loop())

from database.db import Database  # noqa: E402
from plugins import filter as flt  # noqa: E402
from plugins import group_connect, group_settings, health_monitor  # noqa: E402
from plugins import ui_text as u  # noqa: E402


def _doc(index, name=None, size=None):
    return {
        "_id": f"{index:024x}",
        "file_name": name or f"KGF Chapter 2 2022 Tamil copy {index} 1080p mkv",
        "file_size": size if size is not None else 1000 + index,
        "search_tokens": ["kgf"],
    }


class _CountCollection:
    def __init__(self, count, docs=()):
        self.count = count
        self.docs = list(docs)
        self.count_calls = []

    async def count_documents(self, filter_mongo, **kwargs):
        self.count_calls.append((filter_mongo, kwargs))
        return min(self.count, kwargs["limit"])

    def find(self, filter_mongo, projection):
        docs = self.docs

        class _Cursor:
            def limit(self, n):
                self.n = n
                return self

            def max_time_ms(self, _ms):
                return self

            def __aiter__(self):
                self._it = iter(docs[: self.n])
                return self

            async def __anext__(self):
                try:
                    return next(self._it)
                except StopIteration:
                    raise StopAsyncIteration

        return _Cursor()


def _database(cols):
    database = Database.__new__(Database)
    database.file_cols = cols
    database.readable_shard_indices = lambda: list(range(len(cols)))
    return database


# ── 1. count / paging ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_count_uses_indexed_token_filter_per_shard_with_cap():
    cols = [_CountCollection(200), _CountCollection(164)]
    database = _database(cols)
    assert await database.count_search_matches(["kgf"]) == (364, False)
    filter_mongo, kwargs = cols[0].count_calls[0]
    assert filter_mongo == {"search_tokens": {"$all": ["kgf"]}}
    assert kwargs["limit"] == 1001 and kwargs["maxTimeMS"] == 2000

    big = _database([_CountCollection(900), _CountCollection(900)])
    assert await big.count_search_matches(["the"]) == (1000, True)


@pytest.mark.asyncio
async def test_capped_fetch_interleaves_shards_before_the_cut():
    first = [_doc(i, f"Shard One {i}") for i in range(10)]
    second = [_doc(100 + i, f"Shard Two {i}") for i in range(10)]
    database = _database([_CountCollection(10, first), _CountCollection(10, second)])
    docs = await database.fetch_search_matches(["kgf"], limit=6)
    assert len(docs) == 6
    assert sum(d["file_name"].startswith("Shard Two") for d in docs) == 3


@pytest.mark.asyncio
async def test_full_search_returns_every_match_ranked_first():
    matches = [_doc(i) for i in range(364)] + [_doc(999, "Other Show KGF Behind Scenes")]
    database = _database([_CountCollection(365, matches)])
    database.get_search_page = AsyncMock(
        return_value={"results": matches[:5], "next_cursor": None, "tokens": ["kgf"]}
    )
    data = await database.get_full_search_results("kgf chapter 2")
    assert data["total"] == 365 and data["capped"] is False
    assert len(data["ranked"]) + len(data["extra"]) == 365
    assert {d["_id"] for d in data["extra"]} == {_doc(999)["_id"]}


@pytest.mark.asyncio
async def test_full_search_drops_extras_with_the_words_out_of_order():
    show = [_doc(i, f"Breaking Bad S01E01 {i} mkv") for i in range(3)]
    other = _doc(900, "The Bad Guys Breaking In S01E01 mkv")
    database = _database([_CountCollection(4, show + [other])])
    database.get_search_page = AsyncMock(
        return_value={"results": show[:1], "next_cursor": None, "tokens": ["breaking", "bad", "s01e01"]}
    )
    data = await database.get_full_search_results("breaking bad s01e01")
    assert other["_id"] not in {d["_id"] for d in data["ranked"] + data["extra"]}


@pytest.mark.asyncio
async def test_search_all_results_is_uncapped_and_pages_ten_at_a_time(monkeypatch):
    ranked = [_doc(i) for i in range(200)]
    extra = [_doc(1000 + i, f"Unrelated KGF Making {i}") for i in range(64)]
    monkeypatch.setattr(
        flt.db,
        "get_full_search_results",
        AsyncMock(return_value={"ranked": ranked, "extra": extra, "total": 264, "capped": False}),
        raising=False,
    )
    found = await flt.search_all_results("kgf")
    assert found["total"] == 264 and found["capped"] is False
    assert set(found["results"][0]) == {"_id", "file_name", "file_size"}
    # ranked tier first, then the extra tier
    assert found["results"][-1]["file_name"].startswith("Unrelated")
    rows, page, total_pages = flt._build_result_buttons(found["results"], "s", 26)
    assert (page, total_pages) == (26, 27)
    assert len(rows) == 5  # 4 files + page row
    assert [b.text for b in rows[-1]] == [u.BACK, "27 / 27"]


@pytest.mark.asyncio
async def test_session_results_are_capped_at_300_but_total_stays_true(monkeypatch):
    ranked = [_doc(i) for i in range(364)]
    monkeypatch.setattr(
        flt.db,
        "get_full_search_results",
        AsyncMock(return_value={"ranked": ranked, "extra": [], "total": 364, "capped": False}),
        raising=False,
    )
    found = await flt.search_all_results("kgf")
    assert len(found["results"]) == flt.MAX_SESSION_RESULTS == 300
    assert found["total"] == 364
    assert flt._build_result_buttons(found["results"], "s", 99)[1:] == (29, 30)


@pytest.mark.asyncio
async def test_sorting_runs_off_the_event_loop(monkeypatch):
    import threading

    loop_thread = threading.get_ident()
    threads = []
    real_sort = flt._sort_results

    def spy(*args, **kwargs):
        threads.append(threading.get_ident())
        return real_sort(*args, **kwargs)

    monkeypatch.setattr(flt, "_sort_results", spy)
    monkeypatch.setattr(
        flt.db,
        "get_full_search_results",
        AsyncMock(return_value={"ranked": [_doc(1)], "extra": [], "total": 1, "capped": False}),
        raising=False,
    )
    await flt.search_all_results("kgf")
    assert threads and loop_thread not in threads


@pytest.mark.asyncio
async def test_search_all_results_reports_capped_total(monkeypatch):
    monkeypatch.setattr(
        flt.db,
        "get_full_search_results",
        AsyncMock(return_value={"ranked": [_doc(i) for i in range(990)], "extra": [],
                                "total": 1000, "capped": True}),
        raising=False,
    )
    found = await flt.search_all_results("the")
    assert found["total"] == 1000 and found["capped"] is True
    data = {"results": found["results"], "query": "the", "total": 1000, "capped": True}
    message = SimpleNamespace(chat=SimpleNamespace(id=1), id=2, edit_text=AsyncMock())
    monkeypatch.setattr(flt, "telegram_call", lambda fn, **_: fn())
    await flt._render_results_view(None, message, "s", 0, data)
    text = message.edit_text.await_args.kwargs["text"]
    assert "1,000+" in text and "page 1 of 30" in text
    assert "(showing 300)" in text


# ── 3. delivery + GET FILE follow-up ──────────────────────────────────────


@pytest.mark.asyncio
async def test_delivery_sends_warning_and_schedules_get_file_followup(monkeypatch):
    sent = SimpleNamespace(id=10, chat=SimpleNamespace(id=5))
    warning = SimpleNamespace(id=11, chat=SimpleNamespace(id=5))
    client = SimpleNamespace(
        me=SimpleNamespace(username="hubbot"),
        send_cached_media=AsyncMock(return_value=sent),
        send_message=AsyncMock(return_value=warning),
    )
    schedule = AsyncMock()
    monkeypatch.setattr(flt.db, "schedule_deletion", schedule, raising=False)

    async def call(fn, **_):
        return await fn()

    monkeypatch.setattr(flt, "telegram_call", call)
    monkeypatch.setattr(flt, "delivery_guard", lambda *_: SimpleNamespace(
        __aenter__=AsyncMock(), __aexit__=AsyncMock()))
    ok = await flt.deliver_cached_file(
        client, chat_id=5, user_id=7, file_obj_id="abc",
        file_data={"file_id": "F", "file_name": "Leo.2023.Tamil.1080p.mkv", "file_size": 1},
        config={"auto_delete_time": 180}, route="test",
    )
    assert ok is True
    caption = client.send_cached_media.await_args.kwargs["caption"]
    assert caption == u.file_caption("Leo.2023.Tamil.1080p.mkv", audio="Tamil")
    assert client.send_message.await_args.args[1] == u.delete_warning(3)
    schedule.assert_awaited_once_with(
        5, 10, 180, extra_message_ids=None,
        followup={"kind": "get_file", "file_ref": "abc", "edit_message_id": 11},
    )  # the warning is kept and later edited into the GET FILE message


def test_deletion_worker_deletes_file_and_warning_then_sends_get_file(monkeypatch):
    database = SimpleNamespace(complete_deletion=AsyncMock(), retry_deletion=AsyncMock())
    client = SimpleNamespace(
        me=SimpleNamespace(username="hubbot"),
        delete_messages=AsyncMock(),
        send_message=AsyncMock(),
    )

    async def call(fn, **_):
        return await fn()

    monkeypatch.setattr(health_monitor, "db", database)
    monkeypatch.setattr(health_monitor, "telegram_call", call)
    job = {"_id": "j", "chat_id": 5, "message_id": 10, "extra_message_ids": [11],
           "followup": {"kind": "get_file", "file_ref": "abc"}}
    result = asyncio.run(health_monitor.process_deletion_job(client, job))
    assert result == "completed"
    client.delete_messages.assert_awaited_once_with(5, [10, 11])
    database.complete_deletion.assert_awaited_once_with("j")
    args, kwargs = client.send_message.await_args
    assert args == (5, u.file_deleted_text())
    button = kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.text == u.BTN_GET_FILE
    assert button.url == "https://t.me/hubbot?start=file_abc"


def test_get_file_followup_uses_short_retry_and_failure_still_completes(monkeypatch):
    from plugins.telegram_retry import INTERACTIVE_RETRY

    database = SimpleNamespace(complete_deletion=AsyncMock(), retry_deletion=AsyncMock())
    client = SimpleNamespace(me=SimpleNamespace(username="hubbot"), delete_messages=AsyncMock(),
                             send_message=AsyncMock())
    policies = {}

    async def call(fn, route, policy, **_):
        policies[route] = policy
        if route == "scheduled_deletion_followup":
            raise TimeoutError
        return await fn()

    monkeypatch.setattr(health_monitor, "db", database)
    monkeypatch.setattr(health_monitor, "telegram_call", call)
    job = {"_id": "j", "chat_id": 5, "message_id": 10,
           "followup": {"kind": "get_file", "file_ref": "abc"}}
    assert asyncio.run(health_monitor.process_deletion_job(client, job)) == "completed"
    assert policies["scheduled_deletion_followup"] is INTERACTIVE_RETRY
    assert INTERACTIVE_RETRY.max_elapsed <= 10
    database.retry_deletion.assert_not_awaited()  # never re-run, at most once


@pytest.mark.asyncio
async def test_schedule_deletion_persists_extras_and_followup():
    col = SimpleNamespace(update_one=AsyncMock())
    database = Database.__new__(Database)
    database.deletion_col = col
    await database.schedule_deletion(5, 10, 60, extra_message_ids=[11],
                                     followup={"kind": "get_file", "file_ref": "abc"})
    selector, update = col.update_one.await_args.args
    assert selector == {"chat_id": 5, "message_id": 10}
    assert update["$set"]["extra_message_ids"] == [11]
    assert update["$set"]["followup"] == {"kind": "get_file", "file_ref": "abc"}
    assert col.update_one.await_args.kwargs == {"upsert": True}


# ── 4. expired buttons ────────────────────────────────────────────────────


def _callback(data):
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=7),
        message=SimpleNamespace(chat=SimpleNamespace(id=5), reply_text=AsyncMock()),
    )


def _patch_sendfile(monkeypatch, file_data, session):
    monkeypatch.setattr(flt, "answer_callback_safely", AsyncMock())
    monkeypatch.setattr(flt, "enforce_user_action", AsyncMock(
        return_value=SimpleNamespace(allowed=True, config={})))
    monkeypatch.setattr(flt.db, "get_file", AsyncMock(return_value=file_data), raising=False)
    monkeypatch.setattr(flt.db, "get_search", AsyncMock(return_value=session), raising=False)
    gates = AsyncMock(return_value=True)
    monkeypatch.setattr(flt, "check_verification_gates", gates)
    deliver = AsyncMock()
    monkeypatch.setattr(flt, "deliver_cached_file", deliver)
    return gates, deliver


@pytest.mark.asyncio
async def test_expired_file_button_replies_request_expired_with_get_file(monkeypatch):
    gates, deliver = _patch_sendfile(monkeypatch, {"file_id": "F", "file_name": "x"}, None)
    client = SimpleNamespace(me=SimpleNamespace(username="hubbot"), send_message=AsyncMock())
    await flt.send_movie_file(client, _callback("sendfile#abc#oldsession"))
    args, kwargs = client.send_message.await_args
    assert args == (5, u.request_expired_text())
    button = kwargs["reply_markup"].inline_keyboard[0][0]
    assert (button.text, button.url) == (u.BTN_GET_FILE, "https://t.me/hubbot?start=file_abc")
    gates.assert_not_awaited()
    deliver.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_session_and_legacy_buttons_still_deliver(monkeypatch):
    gates, deliver = _patch_sendfile(monkeypatch, {"file_id": "F", "file_name": "x"}, {"results": []})
    client = SimpleNamespace(me=SimpleNamespace(username="hubbot"), send_message=AsyncMock())
    await flt.send_movie_file(client, _callback("sendfile#abc#live"))
    await flt.send_movie_file(client, _callback("sendfile#abc"))
    assert deliver.await_count == 2
    client.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_file_keeps_unavailable_reply(monkeypatch):
    _, deliver = _patch_sendfile(monkeypatch, None, None)
    client = SimpleNamespace(me=SimpleNamespace(username="hubbot"), send_message=AsyncMock())
    callback = _callback("sendfile#abc#old")
    await flt.send_movie_file(client, callback)
    callback.message.reply_text.assert_awaited_once()
    client.send_message.assert_not_awaited()
    deliver.assert_not_awaited()


# ── 5. group clean-up ─────────────────────────────────────────────────────


def _patch_group(monkeypatch, found):
    @asynccontextmanager
    async def slot(_route):
        yield

    monkeypatch.setattr(group_connect, "authorize_user_action", AsyncMock(
        return_value=SimpleNamespace(allowed=True, config={"auto_delete_time": 240})))
    monkeypatch.setattr(group_connect.db, "is_group_banned", AsyncMock(return_value=False), raising=False)
    monkeypatch.setattr(group_connect.db, "get_group", AsyncMock(return_value={"settings": {}}), raising=False)
    monkeypatch.setattr(group_connect.db, "get_prefix_suggestions", AsyncMock(return_value=[]), raising=False)
    group_settings._options_cache.clear()
    monkeypatch.setattr(group_connect.db, "log_missed_search", AsyncMock(return_value=False), raising=False)
    monkeypatch.setattr(group_connect.db, "save_search", AsyncMock(), raising=False)
    monkeypatch.setattr(group_connect.db, "clear_old_searches", AsyncMock(), raising=False)
    schedule = AsyncMock()
    monkeypatch.setattr(group_connect.db, "schedule_deletion", schedule, raising=False)
    monkeypatch.setattr(group_connect, "enforce_search_rate_limits", AsyncMock())
    monkeypatch.setattr(group_connect, "show_search_indicator", AsyncMock(return_value=None))
    monkeypatch.setattr(group_connect, "remove_search_indicator", AsyncMock())
    monkeypatch.setattr(group_connect, "search_slot", slot)
    monkeypatch.setattr(group_connect, "search_all_results", AsyncMock(return_value=found))
    monkeypatch.setattr(group_connect, "_spawn_group_task", lambda coro, key: coro.close())

    async def call(fn, **_):
        return await fn()

    monkeypatch.setattr(group_connect, "telegram_call", call)
    return schedule


def _group_message(text):
    reply = SimpleNamespace(id=99, chat=SimpleNamespace(id=-100))
    return SimpleNamespace(
        text=text, id=1, chat=SimpleNamespace(id=-100),
        from_user=SimpleNamespace(id=7, first_name="Ann"),
        reply_text=AsyncMock(return_value=reply),
    )


@pytest.mark.asyncio
async def test_group_no_result_message_is_deleted_after_a_minute(monkeypatch):
    schedule = _patch_group(monkeypatch, {"results": [], "total": 0, "capped": False})
    client = SimpleNamespace(me=SimpleNamespace(username="hubbot"))
    message = _group_message("zzqx movie")
    await group_connect.group_search(client, message)
    assert message.reply_text.await_args.args[0] == u.no_results_text("zzqx movie")
    schedule.assert_awaited_once_with(-100, 99, 60)


@pytest.mark.asyncio
async def test_group_results_look_like_dm_and_are_deleted_after_delay(monkeypatch):
    results = [flt._slim_result(_doc(i)) for i in range(25)]
    schedule = _patch_group(monkeypatch, {"results": results, "total": 25, "capped": False})
    client = SimpleNamespace(me=SimpleNamespace(username="hubbot"))
    message = _group_message("kgf")
    await group_connect.group_search(client, message)
    kwargs = message.reply_text.await_args.kwargs
    assert kwargs["text"] == u.results_caption("kgf", "Ann", 25, 1, 3)
    rows = kwargs["reply_markup"].inline_keyboard
    assert rows[0][0].text == flt._file_button_label(results[0])
    assert rows[0][0].url.startswith("https://t.me/hubbot?start=file_")
    assert [b.text for b in rows[-1]] == ["1 / 3", u.NEXT]
    schedule.assert_awaited_once_with(-100, 99, 240)


def test_button_label_drops_trailing_video_extension():
    label = flt._file_button_label({"file_name": "KGF 2018 Kannada mkv", "file_size": 900 * 1024 * 1024})
    assert label == "[900.00 MB] KGF 2018 Kannada"
