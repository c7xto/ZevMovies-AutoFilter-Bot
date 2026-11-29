import asyncio

asyncio.set_event_loop(asyncio.new_event_loop())

from database.db import rank_search_results, search_tokens_for_name  # noqa: E402
from plugins.filter import _SEASON_NUM_RE, _sort_results, clean_query  # noqa: E402


def test_clean_query_keeps_title_words():
    assert clean_query("Me Before You") == "me before you"
    assert clean_query("Need for Speed") == "need for speed"
    assert clean_query("I Want to Talk") == "i want to talk"
    assert clean_query("pls send me the movie leo") == "leo"
    assert clean_query("leo movie") == "leo movie"


def test_season_episode_token_is_split():
    tokens = search_tokens_for_name("Breaking.Bad.S01E02.mkv", stored=True)
    assert {"s01e02", "s01", "e02"} <= set(tokens)


def test_exact_title_beats_bigger_sequel():
    files = [
        {"_id": "sequel", "file_name": "Balan The Boy Part 2 2025 1080p", "file_size": 4000},
        {"_id": "exact", "file_name": "Balan The Boy 2024 720p", "file_size": 900},
    ]
    ranked = rank_search_results("balan the boy", files, 10)
    assert [f["_id"] for f in _sort_results(ranked)][0] == "exact"


def test_series_sort_groups_shows_and_parses_1x04():
    results = [
        {"_id": "bcs", "file_name": "Better Call Saul S01E01 720p", "file_size": 1},
        {"_id": "bb2", "file_name": "Breaking Bad S01E02 720p", "file_size": 1},
        {"_id": "ec", "file_name": "El Camino S01E01 720p", "file_size": 1},
        {"_id": "bb4", "file_name": "Breaking Bad 1x04 720p", "file_size": 1},
        {"_id": "bb1", "file_name": "Breaking Bad S01E01 720p", "file_size": 1},
    ]
    assert [f["_id"] for f in _sort_results(results)] == ["bcs", "bb1", "bb2", "bb4", "ec"]


def test_season_regex_ignores_s4u_tag():
    assert not _SEASON_NUM_RE.search("[S4U] Movie 2020")
    assert _SEASON_NUM_RE.search("Show S01E02").group(1) == "1"


def test_exact_title_movie_leads_series_episodes_without_season_query():
    results = [
        {"_id": "e1", "file_name": "Avatar The Last Airbender S01E01 720p", "file_size": 1},
        {"_id": "e2", "file_name": "Avatar The Last Airbender S01E02 720p", "file_size": 1},
        {"_id": "sequel", "file_name": "Avatar The Way of Water 2022 1080p", "file_size": 9},
        {"_id": "film", "file_name": "Avatar.2009.1080p.BluRay.x264.mkv", "file_size": 5},
    ]
    ids = [f["_id"] for f in _sort_results(results, query="avatar")]
    assert ids == ["film", "e1", "e2", "sequel"]
    assert [f["_id"] for f in _sort_results(results, query="avatar 2009")][0] == "film"
    # A season query keeps the series order unchanged.
    assert [f["_id"] for f in _sort_results(results, query="avatar S01")] == ["e1", "e2", "sequel", "film"]
    assert [f["_id"] for f in _sort_results(results)] == ["e1", "e2", "sequel", "film"]
