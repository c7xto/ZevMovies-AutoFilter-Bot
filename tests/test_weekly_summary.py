import asyncio
from datetime import datetime, timedelta

import pytest

from plugins import weekly_summary as ws

TZ = ws.TZ


def at(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=TZ)


def test_monday_send_time_and_wait():
    wed = at(2026, 11, 25, 15)  # Wednesday
    assert ws.monday_send_time(wed) == at(2026, 11, 23, 9)
    # Next Monday 09:00 is 4d 18h away from Wed 15:00
    assert ws.seconds_until_next_send(wed) == timedelta(days=4, hours=18).total_seconds()
    assert ws.seconds_until_next_send(at(2026, 11, 23, 8, 59)) == 60
    assert ws.seconds_until_next_send(at(2026, 11, 23, 9)) == 7 * 86400


def test_week_key_and_dedupe():
    mon = at(2026, 11, 23, 9, 5)
    key = ws.week_key(mon)
    assert key == "2026-W48"
    assert ws.is_due(mon, None)
    assert not ws.is_due(mon, key)
    assert not ws.is_due(at(2026, 11, 23, 8, 0), None)
    assert ws.is_due(at(2026, 11, 30, 9, 0), key)


def test_missed_monday_catch_up_same_week_only():
    last = ws.week_key(at(2026, 11, 16, 9))
    assert ws.is_due(at(2026, 11, 25, 12), last)  # bot was off Monday, sends once
    assert not ws.is_due(at(2026, 11, 25, 12), ws.week_key(at(2026, 11, 25)))


def test_claim_week_is_atomic(monkeypatch):
    class Col:
        def __init__(self):
            self.val = None

        async def update_one(self, flt, upd):
            key = upd["$set"][ws.STATE_KEY]
            ok = self.val != key
            self.val = key
            return type("R", (), {"modified_count": int(ok)})()

    col = Col()
    monkeypatch.setattr(ws.db, "config_col", col, raising=False)
    assert asyncio.run(ws._claim_week("2026-W48")) is True
    assert asyncio.run(ws._claim_week("2026-W48")) is False


def test_metric_failure_shows_na(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("down")

    async def ok_count():
        return 5

    monkeypatch.setattr(ws, "_count_new_users", boom)
    monkeypatch.setattr(ws, "_top_missed", boom)
    monkeypatch.setattr(ws, "_files_added", boom)
    monkeypatch.setattr(ws, "_index_tasks", boom)
    monkeypatch.setattr(ws, "_snapshot_searches_delta", boom)
    monkeypatch.setattr(ws.db, "get_user_count", ok_count, raising=False)
    monkeypatch.setattr(ws.db, "shard_health_snapshot", lambda: [{"cluster": 1, "size_mb": 400}], raising=False)
    end = at(2026, 11, 23, 9)
    text = asyncio.run(ws.build_summary(end - timedelta(days=7), end))
    assert "n/a" in text
    assert "<b>5</b>" in text  # surviving metric still shown
    assert "400/450" in text and "⚠️" in text


def test_cluster_below_threshold_no_warning(monkeypatch):
    monkeypatch.setattr(ws.db, "shard_health_snapshot", lambda: [{"cluster": 1, "size_mb": 100}], raising=False)
    assert "⚠️" not in "".join(ws._cluster_lines())


def test_weekly_command_admin_only(monkeypatch):
    sent = []

    class Msg:
        def __init__(self, uid):
            self.from_user = type("U", (), {"id": uid})()

        async def reply_text(self, text, **k):
            sent.append(text)

    async def fake_build(*a, **k):
        return "SUMMARY"

    monkeypatch.setattr(ws, "build_summary", fake_build)
    monkeypatch.setattr(ws, "ADMIN_ID", [111])
    asyncio.run(ws.weekly_command(None, Msg(999)))
    assert sent == []
    asyncio.run(ws.weekly_command(None, Msg(111)))
    assert sent == ["SUMMARY"]


def _quiet_metrics(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("down")

    for name in ("_count_new_users", "_top_missed", "_files_added", "_index_tasks"):
        monkeypatch.setattr(ws, name, boom)
    monkeypatch.setattr(ws.db, "get_user_count", boom, raising=False)
    monkeypatch.setattr(ws.db, "shard_health_snapshot", lambda: [], raising=False)


def test_failed_send_releases_the_week_claim_and_snapshot(monkeypatch):
    from unittest.mock import AsyncMock

    calls = []

    class Col:
        async def update_one(self, flt, upd):
            calls.append((flt, upd))
            return type("R", (), {"modified_count": 1})()

    config = {ws.STATE_KEY: "2026-W47", ws.SEARCH_SNAPSHOT_KEY: 100}
    monkeypatch.setattr(ws.db, "config_col", Col(), raising=False)
    monkeypatch.setattr(ws.db, "get_config", AsyncMock(return_value=config), raising=False)
    update_config = AsyncMock()
    monkeypatch.setattr(ws.db, "update_config", update_config, raising=False)
    monkeypatch.setattr(ws, "is_due", lambda *a: True)
    monkeypatch.setattr(ws, "send_summary", AsyncMock(side_effect=RuntimeError("telegram down")))
    delays = []

    async def stop(delay):
        delays.append(delay)
        raise asyncio.CancelledError

    monkeypatch.setattr(ws.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ws.run_weekly_summary(None))
    claim, release = calls
    key = claim[1]["$set"][ws.STATE_KEY]
    assert release == ({"_id": "bot_config", ws.STATE_KEY: key}, {"$set": {ws.STATE_KEY: "2026-W47"}})
    update_config.assert_awaited_once_with(ws.SEARCH_SNAPSHOT_KEY, 100)
    assert delays == [300]  # retried on the next loop


def test_send_summary_raises_only_when_no_admin_got_it(monkeypatch):
    from unittest.mock import AsyncMock

    async def fake_build(*a, **k):
        return "SUMMARY"

    monkeypatch.setattr(ws, "build_summary", fake_build)
    monkeypatch.setattr(ws, "ADMIN_ID", [1, 2])
    end = at(2026, 11, 23, 9)
    client = type("C", (), {"send_message": AsyncMock(side_effect=RuntimeError("x"))})()
    with pytest.raises(RuntimeError):
        asyncio.run(ws.send_summary(client, end - timedelta(days=7), end))
    client.send_message = AsyncMock(side_effect=[RuntimeError("x"), None])
    asyncio.run(ws.send_summary(client, end - timedelta(days=7), end))  # one admin got it


def test_weekly_preview_reads_search_delta_without_advancing(monkeypatch):
    from unittest.mock import AsyncMock

    _quiet_metrics(monkeypatch)

    async def total():
        return 150

    monkeypatch.setattr(ws, "_searches_total", total)
    monkeypatch.setattr(ws.db, "get_config", AsyncMock(return_value={ws.SEARCH_SNAPSHOT_KEY: 100}), raising=False)
    update_config = AsyncMock()
    monkeypatch.setattr(ws.db, "update_config", update_config, raising=False)
    end = at(2026, 11, 25, 12)
    text = asyncio.run(ws.build_summary(end - timedelta(days=7), end, advance_search_snapshot=False))
    assert f"{ws.bold('Group Searches')}: <b>50</b>" in text
    update_config.assert_not_awaited()
    assert ws.bold("Most missed (asked this week)") in text

    monkeypatch.setattr(ws.db, "get_config", AsyncMock(return_value={}), raising=False)
    text = asyncio.run(ws.build_summary(end - timedelta(days=7), end, advance_search_snapshot=False))
    assert f"{ws.bold('Group Searches')}: <b>n/a</b>" in text
