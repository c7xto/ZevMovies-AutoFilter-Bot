"""Leading uploader/channel junk in file names (``MM``, ``NewRelease``,
``Hotstar Tamil``, ``@handle``, ``[Channel]``) and the DM poster card:
the junk never reaches parsed titles, and the files' language picks
between same-title, same-year TMDB entries. Offline; names are made up."""

import asyncio
from unittest.mock import AsyncMock

import pytest

asyncio.set_event_loop(asyncio.new_event_loop())

import tmdb  # noqa: E402
from plugins import filter as flt  # noqa: E402
from plugins.release_identity import parse_release  # noqa: E402
from plugins.title_prefix import strip_title_prefix  # noqa: E402


# ── the shared helper ────────────────────────────────────────────────────────
@pytest.mark.parametrize("name, expected", [
    ("MM Leo 2023 Tamil 1080p", "Leo 2023 Tamil 1080p"),
    ("MM_Leo_2023_Tamil_720p", "Leo_2023_Tamil_720p"),
    ("MM-Leo.2023.Malayalam", "Leo.2023.Malayalam"),
    ("NewRelease_Leo_2023", "Leo_2023"),
    ("New Release - Leo 2023", "Leo 2023"),
    ("NEW RELEASES Leo 2023", "Leo 2023"),
    ("#NewRelease Leo 2023", "Leo 2023"),
    ("Hotstar Tamil Leo 2023", "Leo 2023"),
    ("JioHotstar Malayalam Premalu 2024", "Premalu 2024"),
    ("@some_channel Leo 2023", "Leo 2023"),
    ("[Some Channel] Leo 2023", "Leo 2023"),
    ("New Release MM Leo 2023", "Leo 2023"),  # stacked prefixes
])
def test_leading_junk_is_removed(name, expected):
    assert strip_title_prefix(name) == expected


@pytest.mark.parametrize("name", [
    "MM",                      # nothing after the tag
    "MM 2023 Tamil 1080p",     # only a year and metadata after it
    "Hotstar 2023 1080p",      # the "prefix" is the whole title
    "New Release",
    "[Leo] 2023 1080p",        # the bracket held the title itself
    "Mm Leo 2023",             # tags only in exact upper case
    "MMA Fight Night 2023",    # a longer word that starts with MM
    "PM Narendra Modi 2019",   # a real title acronym is not a known tag
    "Leo 2023 MM Tamil",       # only the start of a name is touched
])
def test_conservative_cases_are_kept(name):
    assert strip_title_prefix(name) == name


def test_metadata_callback_is_respected():
    # with the bot's metadata words, "HEVC x265" is not title text either
    assert strip_title_prefix("MM HEVC x265", flt._is_metadata_word) == "MM HEVC x265"
    assert strip_title_prefix("MM Drishyam HEVC", flt._is_metadata_word) == "Drishyam HEVC"


# ── the title parser uses it ─────────────────────────────────────────────────
@pytest.mark.parametrize("name, expected", [
    ("MM Leo 2023 Tamil 1080p.mkv", ("Leo", "2023")),
    ("MM_Leo_2023_Tamil_720p_HEVC.mkv", ("Leo", "2023")),
    ("NewRelease_Leo_(2023)_Tamil_HDRip.mkv", ("Leo", "2023")),
    ("Hotstar Tamil Leo 2023 1080p WEB-DL.mkv", ("Leo", "2023")),
    ("@some_channel Leo 2023 Tamil.mkv", ("Leo", "2023")),
    ("[Some Channel] Leo 2023 Tamil.mkv", ("Leo", "2023")),
    ("MM 2023 Tamil.mkv", ("MM", "2023")),
    ("1917 2019 1080p", ("1917", "2019")),
])
def test_display_title_drops_leading_junk(name, expected):
    assert flt._display_title(name) == expected


def test_parse_release_and_series_titles_drop_leading_junk():
    assert parse_release("MM Leo 2023 Tamil 1080p.mkv")["title"] == "Leo"
    assert parse_release("Leo 2023 Tamil 1080p.mkv")["identity"] == \
        parse_release("NewRelease Leo 2023 Tamil 1080p.mkv")["identity"]
    series = parse_release("MM Dark 2017 S01E01 720p.mkv")
    assert (series["title"], series["season"], series["episodes"]) == ("Dark", 1, [1])


# ── DM poster card ───────────────────────────────────────────────────────────
def _f(index, name):
    return {"_id": f"{index:024x}", "file_name": name, "file_size": 700 * 1024**2}


def test_card_subject_ignores_junk_prefix_and_carries_languages():
    results = [_f(1, "MM Leo 2023 Tamil 1080p.mkv"), _f(2, "MM_Leo_2023_Tamil_720p.mkv"),
               _f(3, "Leo 2023 Tamil 480p.mkv")]
    assert flt._card_subject(results, "leo") == ("Leo", "2023", "movie", ("ta",))
    malayalam = [_f(1, "Hotstar Malayalam Leo 2023 1080p.mkv"), _f(2, "Leo.2023.Malayalam.720p.mkv")]
    assert flt._card_subject(malayalam, "leo 2023") == ("Leo", "2023", "movie", ("ml",))


class _Resp:
    def __init__(self, payload):
        self.payload, self.status = payload, 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def json(self):
        return self.payload


class _Tmdb:
    def __init__(self, results):
        self.results = results

    def get(self, url, params=None):
        path = url.rsplit("/3/", 1)[1]
        if path.startswith("search/movie"):
            year = (params or {}).get("primary_release_year")
            found = [r for r in self.results if r["release_date"].startswith(str(year))]
            return _Resp({"results": found, "total_pages": 1})
        if path.startswith("search/"):
            return _Resp({"results": [], "total_pages": 1})
        return _Resp({})


def _movie(id_, lang):
    return {"id": id_, "title": "Leo", "original_title": "Leo", "release_date": "2023-10-19",
            "original_language": lang, "poster_path": f"/{id_}.jpg", "vote_average": 7.0}


@pytest.mark.asyncio
@pytest.mark.parametrize("lang, expected_id", [("Tamil", 1), ("Malayalam", 2)])
async def test_dm_card_picks_the_film_in_the_files_language(monkeypatch, lang, expected_id):
    fake = _Tmdb([_movie(1, "ta"), _movie(2, "ml"), _movie(3, "en")])
    monkeypatch.setattr(tmdb, "start_tmdb_client", AsyncMock(return_value=fake))
    monkeypatch.setattr(tmdb, "tmdb_configured", lambda: True)
    results = [_f(1, f"MM Leo 2023 {lang} 1080p.mkv"), _f(2, f"Leo.2023.{lang}.720p.mkv")]
    card = await flt._lookup_results_card(results, "leo")
    assert card is not None and card["id"] == expected_id


@pytest.mark.asyncio
async def test_dm_card_without_a_language_stays_ambiguous(monkeypatch):
    fake = _Tmdb([_movie(1, "ta"), _movie(2, "ml")])
    monkeypatch.setattr(tmdb, "start_tmdb_client", AsyncMock(return_value=fake))
    monkeypatch.setattr(tmdb, "tmdb_configured", lambda: True)
    results = [_f(1, "MM Leo 2023 1080p.mkv"), _f(2, "Leo.2023.720p.mkv")]
    assert await flt._lookup_results_card(results, "leo") is None


def test_language_before_the_year_and_kc_tag_leave_the_title():
    from plugins.filter import _display_title

    assert _display_title("KC Leo Tam 2023 720p NF mkv") == ("Leo", "2023")
    assert _display_title("Leo Kannada 2023 1080p NF WEB DL mkv") == ("Leo", "2023")
    assert _display_title("Johnny English 2003 720p mkv") == ("Johnny English", "2003")
    assert _display_title("Hindi Medium 2017 1080p mkv") == ("Hindi Medium", "2017")
