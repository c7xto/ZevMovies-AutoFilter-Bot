"""Poster (TMDB card) matching: title clean-up, the accuracy rule with year
+-1 and language tie-breaks, the TV fallback, cache TTLs and the mini app's
lookup coverage. Offline: TMDB is a routed fake, no network."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

import tmdb
from database.local_state import local_state
from webapp import server as srv
from webapp import titles


# ── fake TMDB routed by kind / year / page ───────────────────────────────────
class _Resp:
    def __init__(self, payload, status=200):
        self.payload, self.status = payload, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def json(self):
        return self.payload


class _Tmdb:
    """``searches[(kind, year_or_None)]`` -> results list (or a list of pages)."""

    def __init__(self, searches=None, details=None, status=200):
        self.searches, self.details, self.status = searches or {}, details or {}, status
        self.calls = []

    def get(self, url, params=None):
        params = dict(params or {})
        self.calls.append((url.rsplit("/3/", 1)[1], params))
        path = url.rsplit("/3/", 1)[1]
        if path.startswith("search/"):
            kind = path.split("/")[1]
            year = params.get("primary_release_year") or params.get("first_air_date_year")
            pages = self.searches.get((kind, year), [])
            if pages and isinstance(pages[0], dict):
                pages = [pages]
            page = int(params.get("page", 1))
            results = pages[page - 1] if page <= len(pages) else []
            return _Resp({"results": results, "total_pages": max(1, len(pages))}, self.status)
        return _Resp(self.details.get(path, {}), self.status)

    def searched(self, kind):
        return [p for path, p in self.calls if path == f"search/{kind}"]


def _use(monkeypatch, fake):
    monkeypatch.setattr(tmdb, "start_tmdb_client", AsyncMock(return_value=fake))
    monkeypatch.setattr(tmdb, "tmdb_configured", lambda: True)
    return fake


def _movie(id_, title, date, lang="en", original=None):
    return {"id": id_, "title": title, "original_title": original or title, "release_date": date,
            "original_language": lang, "poster_path": f"/{id_}.jpg", "vote_average": 7.0}


def _tv(id_, name, date, lang="en"):
    return {"id": id_, "name": name, "original_name": name, "first_air_date": date,
            "original_language": lang, "poster_path": f"/{id_}.jpg"}


JOSEPH_ML = _movie(1, "Joseph", "2018-11-16", "ml", "ജോസഫ്")
JOSEPH_FR = _movie(2, "Joseph", "2018-03-01", "fr")


# ── title clean-up ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("raw,expected", [
    ("【CP】Thenmavin Kombath", "Thenmavin Kombath"),
    ("【CP】 Chithram", "Chithram"),
    ("സിനിമാകലവറ Don t Breathe 2", "Don t Breathe 2"),
    ("K.G.F: Chapter 2", "K.G.F: Chapter 2"),
    ("Amélie", "Amélie"),
    ("ജോസഫ്", ""),
    ("【Leo】", "Leo"),  # the bracket held the title itself
])
def test_card_search_text_drops_wide_bracket_tags_and_foreign_script_tags(raw, expected):
    assert tmdb.card_search_text(raw) == expected


def test_mini_app_titles_drop_wide_bracket_site_tags():
    assert titles.tidy_tokens("【CP】Thenmavin Kombath") == ["Thenmavin", "Kombath"]
    assert titles.tidy_tokens("【CP】Chithram") == ["Chithram"]
    assert titles.tidy_tokens("【Leo】") == ["【Leo】"]  # nothing else left: kept
    assert titles.tidy_tokens("《Wolf Warrior》 2") == ["《Wolf", "Warrior》", "2"]  # CJK title marks stay


# ── the accuracy rule (pure) ─────────────────────────────────────────────────
def _pick(results, title, year, kind="movie", langs=(), **kw):
    return tmdb.pick_card_match(results, tmdb.normalize_title(title), year, kind, set(langs), **kw)


def test_same_title_and_year_told_apart_only_by_language():
    assert _pick([JOSEPH_ML, JOSEPH_FR], "Joseph", "2018", langs=["ml"]) == ("ok", JOSEPH_ML)
    assert _pick([JOSEPH_ML, JOSEPH_FR], "Joseph", "2018") == ("ambiguous", None)
    assert _pick([JOSEPH_ML, JOSEPH_FR], "Joseph", "2018", langs=["hi"]) == ("ambiguous", None)


def test_year_may_be_off_by_one_but_exact_year_wins():
    late = _movie(3, "Churuli", "2021-11-19", "ml")
    assert _pick([late], "Churuli", "2020") == ("ok", late)
    assert _pick([late], "Churuli", "2022") == ("ok", late)
    assert _pick([late], "Churuli", "2019") == ("none", None)
    exact = _movie(4, "Churuli", "2020-01-01", "ta")
    assert _pick([late, exact], "Churuli", "2020") == ("ok", exact)
    both_sides = [_movie(5, "Love", "2019-01-01"), _movie(6, "Love", "2021-01-01")]
    assert _pick(both_sides, "Love", "2020") == ("ambiguous", None)


def test_title_must_match_exactly_title_or_original_title():
    sequel = _movie(7, "Drishyam 2", "2021-02-19", "ml")
    assert _pick([sequel], "Drishyam", "2021") == ("none", None)
    kitchen = _movie(8, "The Great Indian Kitchen", "2021-01-15", "ml", original="Mahathi")
    assert _pick([kitchen], "Mahathi", "2021") == ("ok", kitchen)
    assert _pick([_movie(9, "Kho Kho", "2021-04-15", "ml")], "KHO KHO", "2021")[0] == "ok"


def test_undated_title_needs_the_only_same_title_entry_in_its_language():
    drishyam = [_movie(10, "Drishyam", "2013-12-19", "ml"), _movie(11, "Drishyam", "2015-07-31", "hi")]
    assert _pick(drishyam, "Drishyam", "", langs=["ml"]) == ("ok", drishyam[0])
    assert _pick(drishyam, "Drishyam", "", langs=["ta"])[0] != "ok"
    two_ml = drishyam + [_movie(12, "Drishyam", "1990-01-01", "ml")]
    assert _pick(two_ml, "Drishyam", "", langs=["ml"]) == ("ambiguous", None)


def test_undated_series_needs_one_clearly_known_entry():
    def show(item_id, votes, lang="en", year="2013"):
        return {**_tv(item_id, "Vikings", f"{year}-01-01", lang), "vote_count": votes}

    known, namesake, rival = show(50, 8055), show(51, 10, "hi"), show(52, 1031, "hi")
    for langs in ((), ("hi",), ("en", "hi", "ta")):
        assert _pick([known], "Vikings", "", kind="tv", langs=langs) == ("ok", known)
    for langs in ((), ("en",), ("en", "hi", "ta")):
        assert _pick([namesake, known], "Vikings", "", kind="tv", langs=langs) == ("ok", known)
    assert _pick([namesake, known], "Vikings", "", kind="tv", langs=["hi"]) == ("ambiguous", None)  # either
    assert _pick([known, rival], "Vikings", "", kind="tv", langs=["en", "hi"]) == ("ambiguous", None)
    assert _pick([known, rival], "Vikings", "", kind="tv") == ("ambiguous", None)
    assert _pick([known, rival], "Vikings", "", kind="tv", langs=["en"]) == ("ok", known)  # one language, as before
    assert _pick([namesake], "Vikings", "", kind="tv", langs=["en", "hi"]) == ("ambiguous", None)  # little known
    assert _pick([known], "Vikings", "", kind="tv", langs=["hi"], need_lang=True)[0] != "ok"  # film fallback
    film = {**_movie(53, "Vikings", "2013-01-01", "en"), "vote_count": 9000}
    assert _pick([film], "Vikings", "", langs=["hi"])[0] != "ok"  # films keep the language rule
    assert _pick([], "Vikings", "", kind="tv") == ("none", None)


@pytest.mark.asyncio
async def test_undated_series_is_looked_up_in_any_language(monkeypatch):
    show = {**_tv(54, "Breaking Bad", "2008-01-20", "en"), "vote_count": 19218}
    _use(monkeypatch, _Tmdb({("tv", None): [show]}))
    card = await tmdb.lookup_card("Breaking Bad", "", "tv", ("en", "hi"))
    assert card["id"] == 54 and card["year"] == "2008"


def test_tv_fallback_needs_a_language_match():
    show = _tv(13, "Sathyameva", "2026-01-01", "ml")
    assert _pick([show], "Sathyameva", "2026", kind="tv", langs=["ml"], need_lang=True)[0] == "ok"
    assert _pick([show], "Sathyameva", "2026", kind="tv", langs=["ta"], need_lang=True)[0] != "ok"


# ── lookup_card end to end (fake TMDB) ───────────────────────────────────────
@pytest.mark.asyncio
async def test_language_picks_the_right_joseph(monkeypatch):
    fake = _use(monkeypatch, _Tmdb({("movie", "2018"): [JOSEPH_ML, JOSEPH_FR]},
                                   {"movie/1": {"title": "Joseph", "runtime": 137}}))
    card = await tmdb.lookup_card("Joseph", "2018", "movie", ("ml",))
    assert card["id"] == 1 and card["poster"].endswith("/1.jpg") and card["runtime"] == 137
    assert await tmdb.lookup_card("Joseph", "2018", "movie") is None  # no language: ambiguous
    assert fake.searched("tv") == []


@pytest.mark.asyncio
async def test_neighbouring_year_is_searched_and_card_carries_tmdb_year(monkeypatch):
    fake = _use(monkeypatch, _Tmdb({("movie", "2022"): [_movie(20, "Kaaval", "2022-11-25", "ml")]}))
    card = await tmdb.lookup_card("Kaaval", "2021", "movie", ("ml",))
    assert card["id"] == 20 and card["year"] == "2022"
    years = [p["primary_release_year"] for p in fake.searched("movie")]
    assert years == ["2021", "2020", "2022"]


@pytest.mark.asyncio
async def test_wide_bracket_tag_is_not_sent_to_tmdb(monkeypatch):
    item = _movie(21, "Thenmavin Kombath", "1994-04-13", "ml")
    fake = _use(monkeypatch, _Tmdb({("movie", "1994"): [item]}))
    assert (await tmdb.lookup_card("【CP】Thenmavin Kombath", "1994", "movie", ("ml",)))["id"] == 21
    assert fake.searched("movie")[0]["query"] == "Thenmavin Kombath"


@pytest.mark.asyncio
async def test_movie_without_match_falls_back_to_tv_in_the_files_language(monkeypatch):
    show = _tv(22, "Sathyameva", "2026-02-01", "ml")
    fake = _use(monkeypatch, _Tmdb({("tv", "2026"): [show]}))
    card = await tmdb.lookup_card("Sathyameva", "2026", "movie", ("ml",))
    assert card["kind"] == "tv" and card["id"] == 22
    fake2 = _use(monkeypatch, _Tmdb({("tv", "2026"): [show]}))
    assert await tmdb.lookup_card("Sathyameva", "2026", "movie") is None  # no language known
    assert fake2.searched("tv") == []


@pytest.mark.asyncio
async def test_later_pages_are_checked_for_a_second_same_title_entry(monkeypatch):
    pages = [[_movie(30, "Leo", "2023-10-19", "ta")], [_movie(31, "Leo", "2023-05-01", "ta")]]
    fake = _use(monkeypatch, _Tmdb({("movie", "2023"): pages}))
    assert await tmdb.lookup_card("Leo", "2023", "movie", ("ta",)) is None
    assert [p.get("page", 1) for p in fake.searched("movie")] == [1, 2]


@pytest.mark.asyncio
async def test_undated_lookup_only_with_one_language(monkeypatch):
    fake = _use(monkeypatch, _Tmdb({("movie", None): [_movie(40, "Drishyam", "2013-12-19", "ml")]}))
    assert (await tmdb.lookup_card("Drishyam", "", "movie", ("ml",)))["id"] == 40
    assert await tmdb.lookup_card("Other Film", "", "movie", ("ml", "ta")) is None
    assert await tmdb.lookup_card("Other Film", "", "movie") is None
    assert len(fake.searched("movie")) == 1


def _ttl_left():
    (expires, _), = [v for k, v in local_state._memory.items() if k.startswith(tmdb._CARD_NAMESPACE + ":")]
    return expires - time.time()


@pytest.mark.asyncio
async def test_misses_and_failures_are_cached_briefly_in_a_versioned_namespace(monkeypatch):
    assert tmdb._CARD_NAMESPACE == "tmdb-card-v2"  # old v1 entries (misses included) are ignored
    _use(monkeypatch, _Tmdb())
    assert await tmdb.lookup_card("Nothing Here", "2020") is None
    assert tmdb.CARD_MISS_TTL - 5 < _ttl_left() <= tmdb.CARD_MISS_TTL < tmdb.CARD_TTL
    local_state._memory.clear()
    _use(monkeypatch, _Tmdb(status=500))
    assert await tmdb.lookup_card("Nothing Here", "2020") is None
    assert _ttl_left() <= tmdb.CARD_FAIL_TTL <= 300


@pytest.mark.asyncio
async def test_peek_card_reads_the_cache_without_network(monkeypatch):
    fake = _use(monkeypatch, _Tmdb({("movie", "2018"): [JOSEPH_ML]}))
    assert await tmdb.peek_card("Joseph", "2018", "movie", ("ml",)) == (False, None)
    card = await tmdb.lookup_card("Joseph", "2018", "movie", ("ml",))
    calls = len(fake.calls)
    assert await tmdb.peek_card("JOSEPH", "2018", "movie", ("ml",)) == (True, card)
    assert len(fake.calls) == calls


# ── mini app: subjects and coverage ──────────────────────────────────────────
def _entries(*names):
    return srv._annotate([{"_id": i, "file_name": n} for i, n in enumerate(names)])


def test_subject_is_the_group_title_with_language_codes():
    assert srv._subject(_entries("MM Drishyam 2013 Malayalam BRRip HEVC x265 mkv")) == \
        ("Drishyam", "2013", "movie", ("ml",))
    assert srv._subject(_entries("Sathyameva 2026 S01E06 Malayalam 1080p mkv")) == \
        ("Sathyameva", "2026", "tv", ("ml",))
    assert srv._subject(_entries("Train To Busan 2 Peninsula 2020 English Subtitle srt")) is None
    assert srv._subject(_entries("Some Film Tamil 720p mkv", "Some Film Hindi 480p mkv")) is None
    assert srv._subject(_entries("Some Film Tamil 720p mkv")) == ("Some Film", "", "movie", ("ta",))


@pytest.mark.asyncio
async def test_slow_lookups_finish_in_the_background_and_are_shared(monkeypatch):
    calls = []
    gate = asyncio.Event()

    async def peek(subject):
        return srv._MISS

    async def lookup(subject):
        calls.append(subject)
        await gate.wait()
        return {"poster": "p"}

    monkeypatch.setattr(srv, "card_peek", peek)
    monkeypatch.setattr(srv, "card_lookup", lookup)
    monkeypatch.setattr(srv, "TMDB_REQUEST_WAIT", 0.05)
    subjects = [(f"Film {i}", "2020", "movie", ()) for i in range(10)]
    stats = {}
    first, second = await asyncio.gather(srv.cards_for(subjects, stats), srv.cards_for(subjects))
    assert first == second == [None] * 10 and stats["skipped"] == 10
    gate.set()
    await asyncio.gather(*list(srv._LOOKUPS.values()))
    assert sorted(calls) == sorted(subjects)  # every title once, though two requests asked
    assert srv._LOOKUPS == {}


@pytest.mark.asyncio
async def test_lookup_backlog_is_bounded(monkeypatch):
    gate = asyncio.Event()
    calls = []

    async def peek(subject):
        return srv._MISS

    async def lookup(subject):
        calls.append(subject)
        await gate.wait()
        return None

    monkeypatch.setattr(srv, "card_peek", peek)
    monkeypatch.setattr(srv, "card_lookup", lookup)
    monkeypatch.setattr(srv, "TMDB_REQUEST_WAIT", 0.05)
    monkeypatch.setattr(srv, "TMDB_MAX_QUEUED", 3)
    stats = {}
    await srv.cards_for([(f"Film {i}", "2020", "movie", ()) for i in range(5)], stats)
    assert len(srv._LOOKUPS) == 3 and stats["skipped"] == 5
    gate.set()
    await asyncio.gather(*list(srv._LOOKUPS.values()))
    assert len(calls) == 3 and srv._LOOKUPS == {}
