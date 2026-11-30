"""Poster fallback sources and their safe matching. Offline; names are made up."""

import asyncio
from unittest.mock import AsyncMock

import pytest

asyncio.set_event_loop(asyncio.new_event_loop())

import posters  # noqa: E402
from plugins import live_library as live  # noqa: E402
from plugins.release_identity import parse_release  # noqa: E402


def row(title, year, kind="movie", url="https://example.com/p.jpg"):
    return {"title": title, "year": year, "kind": kind, "url": url}


@pytest.mark.parametrize("name, rows, found", [
    ("House Number Nine 2026 1080p.mkv", [row("House Number Nine: The Return", "2026")], True),
    ("Sathyavani 2026.mkv", [row("Satyavani", "2026")], True),
    ("Golden Harbour Nights 2026.mkv", [row("Golden Harbor Nights", "2026")], True),
    ("Golden Harbour Nights 2026.mkv", [row("Golden Harbor Nights", "2019")], False),
    ("Golden Harbour Nights.mkv", [row("Golden Harbour Nights", "2026")], False),  # undated film
    ("Night Train Part 2 2026.mkv", [row("Night Train Part 3", "2026")], False),
    ("Night Train 2026.mkv", [row("Night Train 2", "2026")], False),
    ("Night Train 2026.mkv", [row("Night Train", "2026", "tv")], False),
    ("Night Train 2026.mkv", [row("Night Train", "2026", url="")], False),
    ("City Mates S01E02.mkv", [row("City Mates", "", "tv")], True),
    ("Rush S01E02.mkv", [row("Rush", "2008", "tv")], False),  # one word, undated
    ("City Mates S01E02.mkv", [row("A City Match", "2026", "tv")], False),
])
def test_matching_is_close_but_never_a_guess(name, rows, found):
    assert bool(posters.choose_poster(parse_release(name), rows)) is found


def test_two_equal_titles_give_no_poster():
    rows = [row("Orbit", "2026", url="https://example.com/1.jpg"), row("Orbit", "2026", url="https://example.com/2.jpg")]
    assert posters.choose_poster(parse_release("Orbit 2026.mkv"), rows) is None


@pytest.mark.asyncio
async def test_a_broken_source_is_skipped_and_the_answer_is_cached(monkeypatch):
    posters._cache.clear()
    good = AsyncMock(return_value=[row("City Mates", "", "tv")])
    monkeypatch.setattr(posters, "SOURCES", (("bad", AsyncMock(side_effect=ValueError())), ("good", good)))
    parsed = parse_release("City Mates S01E01.mkv")
    assert await posters.find_poster(parsed) == await posters.find_poster(parsed) == "https://example.com/p.jpg"
    good.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata, asked", [
    (None, True),
    ({"id": 1, "kind": "movie", "title": "Life", "year": "2026", "poster": None}, True),
    ({"id": 1, "kind": "movie", "title": "Life", "year": "2026", "poster": "https://example.com/tmdb.jpg"}, False),
])
async def test_release_asks_other_sources_only_without_a_tmdb_poster(monkeypatch, metadata, asked):
    from types import SimpleNamespace

    finder = AsyncMock(return_value="https://example.com/p.jpg")
    monkeypatch.setattr(live, "find_poster", finder)
    monkeypatch.setattr(live, "release_metadata", AsyncMock(return_value=metadata))
    persistence = SimpleNamespace(
        candidates=SimpleNamespace(find_one=AsyncMock(return_value=None)), finish=AsyncMock(), attach=AsyncMock())
    parsed = parse_release("Life 2026.mkv")
    await live.resolve_candidate({"identity": parsed["identity"], "parsed": parsed}, persistence, [-1])
    poster = persistence.attach.await_args.args[1]["poster"]
    assert finder.await_count == int(asked)
    assert poster == ("https://example.com/p.jpg" if asked else "https://example.com/tmdb.jpg")
