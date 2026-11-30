"""Poster fallback sources and their safe matching. Offline; names are made up."""

import asyncio
from unittest.mock import AsyncMock

import pytest

asyncio.set_event_loop(asyncio.new_event_loop())

import posters  # noqa: E402
from plugins import live_library as live  # noqa: E402
from plugins.release_identity import parse_release  # noqa: E402


def row(title, year, kind="movie", url="https://example.com/p.jpg", **details):
    return posters._row(title, year, kind, url, **details)


@pytest.mark.parametrize("name, rows, found", [
    ("House Number Nine 2026 1080p.mkv", [row("House Number Nine: The Return", "2026")], True),
    ("Sathyavani 2026.mkv", [row("Satyavani", "2026")], True),
    ("Golden Harbour Nights 2026.mkv", [row("Golden Harbor Nights", "2026")], True),
    ("Golden Harbour Nights 2026.mkv", [row("Golden Harbor Nights", "2019")], False),
    ("Golden Harbour Nights.mkv", [row("Golden Harbour Nights", "2026")], False),  # undated film
    ("Night Train Part 2 2026.mkv", [row("Night Train Part 3", "2026")], False),
    ("Night Train 2026.mkv", [row("Night Train 2", "2026")], False),
    ("Night Train 2026.mkv", [row("Night Train", "2026", "tv")], False),
    ("City Mates S01E02.mkv", [row("City Mates", "", "tv")], True),
    ("Rush S01E02.mkv", [row("Rush", "2008", "tv")], False),  # one word, undated
    ("City Mates S01E02.mkv", [row("A City Match", "2026", "tv")], False),
])
def test_matching_is_close_but_never_a_guess(name, rows, found):
    assert bool(posters.choose_row(parse_release(name), rows)) is found


def test_two_equal_titles_give_nothing():
    rows = [row("Orbit", "2026", url="https://example.com/1.jpg"), row("Orbit", "2026", url="https://example.com/2.jpg")]
    assert posters.choose_row(parse_release("Orbit 2026.mkv"), rows) is None


@pytest.mark.asyncio
async def test_sources_fill_each_others_gaps_and_a_broken_one_is_skipped(monkeypatch):
    posters._cache.clear()
    first = AsyncMock(return_value=[row("City Mates", "2026", "tv")])
    other_show = AsyncMock(return_value=[row("City Mates", "2009", "tv", overview="Wrong show", genres=["News"])])
    details = AsyncMock(return_value=[row("City Mates", "2026", "tv", url="https://example.com/late.jpg",
                                          overview="<p>Two &amp; two</p>", genres=["Drama"], rating=7.1, rating_source="IMDb")])
    monkeypatch.setattr(posters, "SOURCES", (
        ("bad", AsyncMock(side_effect=ValueError())), ("a", first), ("b", other_show), ("c", details)))
    parsed = parse_release("City Mates S01E01.mkv")
    found = await posters.find_details(parsed)
    assert found == {"poster": "https://example.com/p.jpg", "year": "2026", "overview": "Two & two",
                     "genres": ["Drama"], "rating": 7.1, "rating_source": "IMDb"}
    assert await posters.find_details(parsed) == found and first.await_count == 1


TMDB = {"id": 1, "kind": "movie", "title": "Life", "year": "2026", "poster": "https://example.com/tmdb.jpg",
        "overview": "TMDB story", "genres": ["Action"], "rating": 6.0}
FOUND = {"poster": "https://example.com/p.jpg", "overview": "Other story", "genres": ["Drama"], "rating": 7.1,
         "rating_source": "IMDb"}


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata, asked, poster, story, label", [
    (None, True, "https://example.com/p.jpg", "Other story", "⭐ IMDb 7.1"),
    ({**TMDB, "poster": None}, True, "https://example.com/p.jpg", "TMDB story", "⭐ TMDB 6.0"),
    (TMDB, False, "https://example.com/tmdb.jpg", "TMDB story", "⭐ TMDB 6.0"),
])
async def test_release_asks_other_sources_only_for_what_tmdb_lacks(monkeypatch, metadata, asked, poster, story, label):
    from types import SimpleNamespace

    finder = AsyncMock(return_value=FOUND)
    monkeypatch.setattr(live, "find_details", finder)
    monkeypatch.setattr(live, "release_metadata", AsyncMock(return_value=metadata))
    persistence = SimpleNamespace(
        candidates=SimpleNamespace(find_one=AsyncMock(return_value=None)), finish=AsyncMock(), attach=AsyncMock())
    parsed = parse_release("Life 2026.mkv")
    await live.resolve_candidate({"identity": parsed["identity"], "parsed": parsed}, persistence, [-1])
    result = persistence.attach.await_args.args[1]
    assert finder.await_count == int(asked) and result["poster"] == poster and result["overview"] == story
    assert label in live.release_caption({"metadata": result}, {"languages": [], "qualities": []})
