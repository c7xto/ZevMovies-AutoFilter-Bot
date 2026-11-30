"""DM results v2: TMDB card accuracy + cache, filters, labels, page row,
send-all episode selection, callback_data size and button styles."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram.enums import ButtonStyle

asyncio.set_event_loop(asyncio.new_event_loop())

import tmdb  # noqa: E402
from plugins import filter as flt  # noqa: E402
from plugins import live_library, req_fsub  # noqa: E402
from plugins import ui_text as u  # noqa: E402
from plugins.mobile_ui import display_width  # noqa: E402

GB = 1024**3
MB = 1024**2


def _f(index, name, size=700 * MB):
    return {"_id": f"{index:024x}", "file_name": name, "file_size": size}


def _rows(markup):
    return markup.inline_keyboard


# ── TMDB fake ────────────────────────────────────────────────────────────────
class _Resp:
    def __init__(self, status, payload):
        self.status, self.payload = status, payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def json(self):
        return self.payload


class _Session:
    """Routes ``search/...`` and ``movie/<id>`` / ``tv/<id>`` to canned payloads."""

    def __init__(self, search, detail=None, status=200, delay=0):
        self.search, self.detail, self.status, self.delay = search, detail or {}, status, delay
        self.calls = []

    def get(self, url, params=None):
        self.calls.append((url, params))
        session = self

        class _Ctx:
            async def __aenter__(self):
                if session.delay:
                    await asyncio.sleep(session.delay)
                payload = session.search if "/search/" in url else session.detail
                return _Resp(session.status, payload)

            async def __aexit__(self, *_):
                return None

        return _Ctx()


def _use_session(monkeypatch, session):
    monkeypatch.setattr(tmdb, "start_tmdb_client", AsyncMock(return_value=session))
    monkeypatch.setattr(tmdb, "tmdb_configured", lambda: True)


LEO = {"id": 1, "title": "Leo", "original_title": "லியோ", "release_date": "2023-10-19",
       "poster_path": "/leo.jpg", "vote_average": 7.2}
LEO_DETAIL = {"title": "Leo", "runtime": 164, "genres": [{"name": "Action"}, {"name": "Thriller"}],
              "vote_average": 7.24, "poster_path": "/leo.jpg"}


# ── 1. accuracy rule: subject ────────────────────────────────────────────────
def test_subject_exact_title_and_majority_year():
    results = [_f(1, "Leo 2023 Tamil 1080p mkv"), _f(2, "Leo.2023.Telugu.720p.mkv"),
               _f(3, "Leo 2023 Hindi 480p"), _f(4, "Leo Tamil srt", 10)]
    assert flt._card_subject(results, "leo") == ("Leo", "2023", "movie", ("hi", "ta", "te"))


def test_subject_uses_query_year_and_rejects_conflicts():
    no_year = [_f(1, "Leo Tamil 1080p"), _f(2, "Leo Telugu 720p")]
    assert flt._card_subject(no_year, "leo") is None  # year missing
    assert flt._card_subject(no_year, "leo 2023") == ("Leo", "2023", "movie", ("ta", "te"))
    with_year = [_f(1, "Leo 2023 Tamil 1080p"), _f(2, "Leo 2023 Telugu 720p")]
    assert flt._card_subject(with_year, "leo 2021") is None  # query and files disagree


def test_subject_rejects_tied_years_and_no_dominant_title():
    tied = [_f(1, "Drishyam 2013 Malayalam"), _f(2, "Drishyam 2015 Hindi")]
    assert flt._card_subject(tied, "drishyam") is None
    mixed = [_f(1, "KGF Chapter 1 2018 Tamil"), _f(2, "KGF Chapter 2 2022 Tamil"),
             _f(3, "KGF Making 2022")]
    assert flt._card_subject(mixed, "kgf") is None


def test_subject_numeric_title_is_not_read_as_query_year():
    results = [_f(1, "1917 2019 1080p"), _f(2, "1917 (2019) 720p")]
    assert flt._card_subject(results, "1917") == ("1917", "2019", "movie", ())


def test_subject_series_uses_tv():
    results = [_f(i, f"Dark 2017 S01E0{i} 720p") for i in range(1, 4)]
    assert flt._card_subject(results, "dark s01") == ("Dark", "2017", "tv", ())


def test_subject_query_title_must_equal_dominant_title():
    kgf1 = [_f(i, f"KGF Chapter 1 2018 Tamil {q}") for i, q in enumerate(("1080p", "720p", "480p"))]
    assert flt._card_subject(kgf1, "kgf chapter 2") is None
    assert flt._card_subject(kgf1, "kgf chapter 1") == ("KGF Chapter 1", "2018", "movie", ("ta",))
    drishyam = [_f(i, f"Drishyam 2013 Malayalam {q}") for i, q in enumerate(("1080p", "720p"))]
    assert flt._card_subject(drishyam, "drishyam 2") is None
    premalu = [_f(1, "Premalu 2024 Malayalam 1080p"), _f(2, "Premalu 2024 Malayalam 720p")]
    assert flt._card_subject(premalu, "premam") is None
    # language, quality, year and season words in the query are not title words
    leo = [_f(1, "Leo 2023 Tamil 1080p"), _f(2, "Leo 2023 Telugu 720p")]
    assert flt._card_subject(leo, "leo tamil 1080p 2023") == ("Leo", "2023", "movie", ("ta", "te"))
    assert flt._card_subject(leo, "leo movie") is None


def test_subject_film_and_series_with_one_title_is_ambiguous():
    fargo = [_f(1, "Fargo 1996 1080p")] + [_f(i, f"Fargo 2014 S01E0{i} 720p") for i in range(2, 6)]
    assert flt._card_subject(fargo, "fargo") is None


def test_subject_any_year_conflict_gives_no_card():
    drishyam = [_f(i, f"Drishyam 2013 Malayalam {i}") for i in range(3)] + [_f(9, "Drishyam 2015 Hindi")]
    assert flt._card_subject(drishyam, "drishyam") is None
    assert flt._card_subject(drishyam, "drishyam 2013") is None


def test_subject_year_must_cover_half_the_files_or_come_from_query():
    vikram = [_f(i, "Vikram Tamil 720p") for i in range(9)] + [_f(9, "Vikram 1986 Tamil 720p")]
    assert flt._card_subject(vikram, "vikram") is None
    assert flt._card_subject(vikram, "vikram 1986") == ("Vikram", "1986", "movie", ("ta",))


# ── 1. accuracy rule: TMDB match ─────────────────────────────────────────────
@pytest.mark.asyncio
async def test_exact_title_and_year_gives_card(monkeypatch):
    session = _Session({"results": [LEO, {**LEO, "id": 2, "title": "Leo Das"}], "total_pages": 1}, LEO_DETAIL)
    _use_session(monkeypatch, session)
    card = await tmdb.lookup_card("Leo", "2023", "movie")
    assert card["title"] == "Leo" and card["year"] == "2023" and card["runtime"] == 164
    assert card["rating"] == 7.2 and card["genres"] == ["Action", "Thriller"]
    assert card["poster"].endswith("/leo.jpg")
    assert session.calls[0][1]["primary_release_year"] == "2023"


@pytest.mark.asyncio
async def test_original_title_also_matches(monkeypatch):
    item = {"id": 5, "title": "The Great Indian Kitchen", "original_title": "Mahathi",
            "release_date": "2021-01-15"}
    _use_session(monkeypatch, _Session({"results": [item], "total_pages": 1}, {}))
    assert (await tmdb.lookup_card("Mahathi", "2021"))["id"] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"results": [LEO, {**LEO, "id": 9}], "total_pages": 1},  # two entries share title + year
        {"results": [{**LEO, "title": "Leo Das", "original_title": "Leo Das"}], "total_pages": 1},
        {"results": [{**LEO, "release_date": "2021-01-01"}], "total_pages": 1},  # year off by two
        {"results": [LEO], "total_pages": 4},  # too many pages to check completely
        {"results": [], "total_pages": 0},
    ],
)
async def test_ambiguous_or_inexact_match_gives_no_card(monkeypatch, payload):
    _use_session(monkeypatch, _Session(payload, LEO_DETAIL))
    assert await tmdb.lookup_card("Leo", "2023") is None


@pytest.mark.asyncio
async def test_tmdb_error_and_timeout_give_no_card(monkeypatch):
    _use_session(monkeypatch, _Session({}, status=500))
    assert await tmdb.lookup_card("Leo", "2023") is None
    monkeypatch.setattr(tmdb, "CARD_TIMEOUT", 0.05)
    _use_session(monkeypatch, _Session({"results": [LEO]}, LEO_DETAIL, delay=1))
    assert await tmdb.lookup_card("Vikram", "2022") is None


@pytest.mark.asyncio
async def test_missing_year_never_calls_tmdb(monkeypatch):
    session = _Session({"results": [LEO]}, LEO_DETAIL)
    _use_session(monkeypatch, session)
    assert await tmdb.lookup_card("Leo", "") is None
    assert session.calls == []


# ── 1. cache ────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_lookup_is_cached_including_negatives(monkeypatch):
    session = _Session({"results": [LEO], "total_pages": 1}, LEO_DETAIL)
    _use_session(monkeypatch, session)
    first = await tmdb.lookup_card("Leo", "2023")
    assert await tmdb.lookup_card("LEO", "2023") == first
    assert len(session.calls) == 2  # one search + one details, then cache
    empty = _Session({"results": [], "total_pages": 0})
    _use_session(monkeypatch, empty)
    assert await tmdb.lookup_card("Nothing", "2020") is None
    assert await tmdb.lookup_card("Nothing", "2020") is None
    assert len(empty.calls) == 3  # exact year, then the years either side; then cached


def _session_data(results, query="leo", **extra):
    return {"results": results, "query": query, "total": len(results), "capped": False,
            "user_id": 7, "first_name": "Ann", **extra}


class _Store:
    def __init__(self, data):
        self.data = data

    async def get_search(self, _sid):
        return self.data

    async def save_search(self, _sid, data, ttl=600):
        self.data = data


def _photo_message():
    return SimpleNamespace(chat=SimpleNamespace(id=1), id=5, photo=object(), edit_caption=AsyncMock(),
                           edit_text=AsyncMock(), delete=AsyncMock())


@pytest.mark.asyncio
async def test_first_render_sends_poster_and_paging_never_calls_tmdb(monkeypatch):
    results = [_f(i, f"Leo 2023 Tamil copy {i} 1080p") for i in range(25)]
    store = _Store(_session_data(results))
    monkeypatch.setattr(flt, "db", store)
    monkeypatch.setattr(flt, "telegram_call", lambda fn, **_: fn())
    card = {"title": "Leo", "year": "2023", "rating": 7.2, "genres": ["Action"], "runtime": 164,
            "poster": "https://image.tmdb.org/t/p/w500/leo.jpg"}
    lookup = AsyncMock(return_value=card)
    monkeypatch.setattr(flt, "_lookup_results_card", lookup)
    sent = _photo_message()
    client = SimpleNamespace(send_photo=AsyncMock(return_value=sent), send_message=AsyncMock())
    indicator = SimpleNamespace(chat=SimpleNamespace(id=1), id=3, sticker=object(), delete=AsyncMock())

    assert await flt.show_results(client, indicator, "sid", 0) is sent
    caption = client.send_photo.await_args.kwargs["caption"]
    assert "TMDB 7.2 · Action · 2h 44m" in caption and "page 1 of 3" in caption
    assert store.data["card"] == card

    await flt._render_results_view(client, sent, "sid", 1, store.data)
    kwargs = sent.edit_caption.await_args.kwargs
    assert "page 2 of 3" in sent.edit_caption.await_args.args[0]
    assert kwargs["reply_markup"].inline_keyboard[-1][1].text == "2 / 3"
    assert lookup.await_count == 1


@pytest.mark.asyncio
async def test_no_card_falls_back_to_text_header(monkeypatch):
    store = _Store(_session_data([_f(1, "Leo Tamil"), _f(2, "Leo Telugu")]))
    monkeypatch.setattr(flt, "db", store)
    monkeypatch.setattr(flt, "telegram_call", lambda fn, **_: fn())
    monkeypatch.setattr(flt.tmdb, "tmdb_configured", lambda: True)
    lookup = AsyncMock()
    monkeypatch.setattr(flt.tmdb, "lookup_card", lookup)
    message = SimpleNamespace(chat=SimpleNamespace(id=1), id=3, edit_text=AsyncMock())
    await flt.show_results(SimpleNamespace(), message, "sid", 0)
    text = message.edit_text.await_args.kwargs["text"]
    assert text.startswith("🔍") and "2</b> files · page 1 of 1" in text
    assert store.data["card"] is None
    lookup.assert_not_awaited()  # no year -> no TMDB call at all


# ── 2. filters ──────────────────────────────────────────────────────────────
MIXED = [
    _f(1, "Leo 2023 Malayalam 1080p"), _f(2, "Leo 2023 Malayalam 720p"),
    _f(3, "Leo 2023 Tamil 1080p"), _f(4, "Leo 2023 Telugu 480p"),
    _f(5, "Leo 2023 Kannada 720p"), _f(6, "Leo 2023 English 720p"),
]


def test_filter_rows_only_present_options_max_four():
    rows = flt._filter_rows(MIXED, "sid")
    assert [b.text for b in rows[0]] == ["✓ All", "Malayalam", "Tamil", "English"]
    assert [b.text for b in rows[1]] == ["✓ Any", "1080p", "720p", "480p"]
    assert rows[0][0].style == ButtonStyle.DEFAULT and rows[0][1].style == ButtonStyle.DEFAULT and rows[0][0].text.startswith("✓")
    only_tamil = [_f(1, "Leo 2023 Tamil 1080p"), _f(2, "Leo 2023 Tamil 1080p HEVC")]
    assert flt._filter_rows(only_tamil, "sid") == []  # nothing to choose


def test_quality_row_follows_selected_language():
    rows = flt._filter_rows(MIXED, "sid", lang="Malayalam")
    assert [b.text for b in rows[0]][:2] == ["All", "✓ Malayalam"]
    assert [b.text for b in rows[1]] == ["✓ Any", "1080p", "720p"]


@pytest.mark.asyncio
async def test_filter_tap_edits_in_place_resets_page_and_counts(monkeypatch):
    results = [_f(i, f"Leo 2023 {'Tamil' if i % 2 else 'Malayalam'} {i} 1080p") for i in range(30)]
    store = _Store(_session_data(results, card=None))
    monkeypatch.setattr(flt, "db", store)
    monkeypatch.setattr(flt, "telegram_call", lambda fn, **_: fn())
    monkeypatch.setattr(flt, "enforce_user_action", AsyncMock(return_value=SimpleNamespace(allowed=True)))
    monkeypatch.setattr(flt, "answer_callback_safely", AsyncMock())
    message = SimpleNamespace(chat=SimpleNamespace(id=1), id=3, edit_text=AsyncMock())
    callback = SimpleNamespace(data="rf#sid#l#Tamil", message=message, from_user=SimpleNamespace(id=7),
                               answer=AsyncMock(), id="cb")
    await flt.handle_result_filter(SimpleNamespace(), callback)
    kwargs = message.edit_text.await_args.kwargs
    assert "15</b> files · Tamil · page 1 of 2" in kwargs["text"]
    rows = kwargs["reply_markup"].inline_keyboard
    assert rows[0][2].text == "✓ Tamil"
    assert [b.text for b in rows[-1]] == ["1 / 2", u.NEXT]
    assert store.data["flt_lang"] == "Tamil"

    # a quality the new language lacks is reset instead of leaving an empty page
    store.data.update(flt_lang=None, flt_qual="1080p")
    store.data["results"] = results + [_f(99, "Leo 2023 Hindi 720p")]
    callback.data = "rf#sid#l#Hindi"
    await flt.handle_result_filter(SimpleNamespace(), callback)
    assert store.data["flt_qual"] is None
    callback.data = "rf#sid#l#Klingon"
    await flt.handle_result_filter(SimpleNamespace(), callback)
    assert store.data["flt_lang"] == "Hindi"


# ── 3. labels ───────────────────────────────────────────────────────────────
def test_label_format_and_width():
    label = flt._file_button_label({"file_name": "KGF.2018.Tamil.1080p.x265.mkv", "file_size": int(1.39 * GB) + 1})
    assert label == "[1.39 GB] KGF 2018 Tamil 1080p x265"
    assert flt._file_button_label({"file_name": "Leo.mkv", "file_size": 700 * MB + 5}) == "[700.00 MB] Leo"
    long = flt._file_button_label({"file_name": "[TamilMV] " + "Very Long Name " * 8 + ".mkv", "file_size": GB})
    assert long.endswith("…") and display_width(long) <= 60 and "TamilMV" not in long
    assert "𝗟" not in flt._file_button_label({"file_name": "Leo", "file_size": 1})


# ── 4. page row ─────────────────────────────────────────────────────────────
def test_page_row():
    assert flt._nav_row("page", "s", 0, 1) == []
    first = flt._nav_row("page", "s", 0, 9)
    assert [b.text for b in first] == ["1 / 9", "Next ▶"]
    assert first[0].callback_data == "ignore" and first[1].style == ButtonStyle.SUCCESS
    last = flt._nav_row("grppage", "s", 8, 9)
    assert [b.text for b in last] == ["◀ Back", "9 / 9"] and last[0].style == ButtonStyle.PRIMARY
    assert u.BACK == "◀ Back" and u.NEXT == "Next ▶"
    # the raw markup keeps all three on one row (no mobile reflow)
    assert len(flt.results_markup([flt._nav_row("page", "s", 4, 9)]).inline_keyboard[0]) == 3


# ── 6. send all episodes ────────────────────────────────────────────────────
def _season(count=3, show="Breaking Bad", season=1):
    files = []
    for ep in range(1, count + 1):
        tag = f"S{season:02d}E{ep:02d}"
        files += [
            _f(ep * 10 + 1, f"{show} {tag} Malayalam 720p mkv", 400 * MB),
            _f(ep * 10 + 2, f"{show} {tag} English 1080p mkv", int(1.5 * GB)),
            _f(ep * 10 + 3, f"{show} {tag} English 2160p mkv", 3 * GB),
        ]
    files.append(_f(9999, f"{show} S{season:02d}E01 English srt", 50_000))
    return files


def test_send_all_picks_largest_under_2gb_in_episode_order_and_skips_subtitles():
    picks = flt._pick_episode_files(_season(3), "breaking bad s01")
    assert [p["file_name"] for p in picks] == [
        "Breaking Bad S01E01 English 1080p mkv",
        "Breaking Bad S01E02 English 1080p mkv",
        "Breaking Bad S01E03 English 1080p mkv",
    ]
    assert all(not p["file_name"].endswith("srt") for p in picks)


def test_send_all_prefers_selected_filter():
    picks = flt._pick_episode_files(_season(2), "breaking bad", lang="Malayalam")
    assert [p["file_size"] for p in picks] == [400 * MB, 400 * MB]
    picks = flt._pick_episode_files(_season(2), "breaking bad", lang="Tamil", qual="720p")
    assert all("Malayalam 720p" in p["file_name"] for p in picks)  # quality-only fallback


def test_send_all_any_quality_prefers_1080p_over_a_2160p_under_2gb():
    files = [
        _f(1, "Show S01E01 English 2160p mkv", int(1.9 * GB)),
        _f(2, "Show S01E01 English 1080p mkv", int(1.2 * GB)),
        _f(3, "Show S01E02 English 2160p mkv", int(1.9 * GB)),
        _f(4, "Show S01E02 English 720p mkv", 600 * MB),
    ]
    picks = flt._pick_episode_files(files, "show s01")
    assert [p["_id"][-1] for p in picks] == ["2", "4"]
    assert [p["_id"][-1] for p in flt._pick_episode_files(files, "show s01", qual="2160p")] == ["1", "3"]


def test_send_all_caps_at_30():
    picks = flt._pick_episode_files(_season(35), "breaking bad s01")
    assert len(picks) == 30 and picks[-1]["file_name"].startswith("Breaking Bad S01E30")


def test_send_all_detection():
    assert flt._season_episodes(_season(3), "breaking bad")  # all share series + season
    assert not flt._season_episodes(_season(3), "breaking bad s01e02")  # episode query
    two_seasons = _season(2) + _season(2, season=2)
    assert not flt._season_episodes(two_seasons, "breaking bad")
    assert flt._season_episodes(two_seasons, "breaking bad s02")
    with_movie = _season(2) + [_f(5000, "El Camino 2019 1080p")]
    assert not flt._season_episodes(with_movie, "breaking bad")
    assert not flt._season_episodes([_f(1, "Show S01E01 720p")], "show")  # one episode only


def test_send_all_button_only_for_season_results():
    rows, *_ = flt._build_dm_rows(_session_data(_season(3), "breaking bad s01"), "sid", 0)
    buttons = [b for row in rows for b in row if b.text == u.BTN_SEND_ALL]
    assert len(buttons) == 1 and buttons[0].style == ButtonStyle.DEFAULT
    assert buttons[0].callback_data == "sendall#sid#3"
    rows, *_ = flt._build_dm_rows(_session_data(MIXED), "sid", 0)
    assert not any(b.text == u.BTN_SEND_ALL for row in rows for b in row)


@pytest.fixture
def send_all_env(monkeypatch):
    from contextlib import asynccontextmanager

    from database.local_state import LocalState

    store = _Store(_session_data(_season(3), "breaking bad s01"))
    store.get_file = AsyncMock(side_effect=lambda fid: {"_id": fid, "file_id": fid, "file_name": "x"})
    store.schedule_deletion = AsyncMock()
    monkeypatch.setattr(flt, "db", store)
    monkeypatch.setattr(flt, "local_state", LocalState())
    answer = AsyncMock()
    monkeypatch.setattr(flt, "answer_callback_safely", answer)
    monkeypatch.setattr(flt, "enforce_user_action", AsyncMock(return_value=SimpleNamespace(allowed=True, config={})))
    gates = AsyncMock(return_value=True)
    monkeypatch.setattr(flt, "check_verification_gates", gates)
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(flt, "_send_cached_file", sent)
    sleeps = []
    monkeypatch.setattr(flt.asyncio, "sleep", AsyncMock(side_effect=lambda s: sleeps.append(s)))

    @asynccontextmanager
    async def guard(*_):
        yield

    monkeypatch.setattr(flt, "delivery_guard", guard)
    tasks = []
    monkeypatch.setattr(flt.supervisor, "spawn", lambda coro, **kw: tasks.append((coro, kw)))
    note = SimpleNamespace(chat=SimpleNamespace(id=1), id=77)
    client = SimpleNamespace(send_message=AsyncMock(return_value=note))
    callback = SimpleNamespace(data="sendall#sid", from_user=SimpleNamespace(id=7),
                               message=SimpleNamespace(chat=SimpleNamespace(id=1)))
    return SimpleNamespace(store=store, answer=answer, gates=gates, sent=sent, sleeps=sleeps,
                           tasks=tasks, client=client, callback=callback)


@pytest.mark.asyncio
async def test_send_all_gates_once_then_sends_spaced(send_all_env):
    env = send_all_env
    await flt.send_all_episodes(env.client, env.callback)
    env.gates.assert_awaited_once()
    assert env.gates.await_args.args[2] == "sendall_sid"  # join prompt waits for the batch
    (coro, kw), = env.tasks
    assert kw["key"] == "sendall:7"
    await coro
    assert env.sent.await_count == 3 and all(c.kwargs["warn"] is False for c in env.sent.await_args_list)
    assert env.sleeps == [flt.SEND_ALL_GAP_SECONDS] * 2 and flt.SEND_ALL_GAP_SECONDS >= 1
    note_text = env.client.send_message.await_args.args[1]
    assert u.bold("Sending") in note_text and "of" not in note_text.split("…")[0]
    env.store.schedule_deletion.assert_awaited_once_with(1, 77, 300)  # the note goes with the files


@pytest.mark.asyncio
async def test_send_all_stops_on_first_failure(send_all_env):
    env = send_all_env
    env.sent.side_effect = [True, False, True]
    await flt.send_all_episodes(env.client, env.callback)
    await env.tasks[0][0]
    assert env.sent.await_count == 2
    assert env.client.send_message.await_args.args[1] == "Stopped after 1 of 3; tap Send all to retry."


@pytest.mark.asyncio
async def test_send_all_note_says_n_of_m_when_capped_or_missing(send_all_env):
    env = send_all_env
    env.store.data = _session_data(_season(35), "breaking bad s01")
    await flt.send_all_episodes(env.client, env.callback)
    await env.tasks[0][0]
    assert f"30 of 35 {u.bold('episodes')}" in env.client.send_message.await_args_list[0].args[1]

    missing = {str(p["_id"]) for p in flt._pick_episode_files(_season(3), "breaking bad s01")[:1]}
    env.store.get_file.side_effect = lambda fid: None if fid in missing else {"_id": fid, "file_id": fid, "file_name": "x"}
    env.client.send_message.reset_mock()
    await flt._send_episode_batch(env.client, 1, 7, flt._pick_episode_files(_season(3), "x"), {}, 3)
    assert f"2 of 3 {u.bold('episodes')}" in env.client.send_message.await_args_list[0].args[1]


@pytest.mark.asyncio
async def test_send_all_one_batch_per_user_per_120s(send_all_env):
    env = send_all_env
    await flt.send_all_episodes(env.client, env.callback)
    await flt.send_all_episodes(env.client, env.callback)
    assert len(env.tasks) == 1 and env.gates.await_count == 1
    env.tasks[0][0].close()
    assert env.answer.await_args.kwargs.get("show_alert") is True
    assert flt.SEND_ALL_COOLDOWN_SECONDS == 120


@pytest.mark.asyncio
async def test_batch_files_have_no_get_file_followup_but_still_auto_delete(monkeypatch):
    monkeypatch.setattr(flt, "telegram_call", lambda fn, **_: fn())
    auto_delete = AsyncMock()
    monkeypatch.setattr(flt, "_auto_delete_file", auto_delete)
    sent_msg = SimpleNamespace(id=9, chat=SimpleNamespace(id=1))
    client = SimpleNamespace(me=SimpleNamespace(username="bot"), send_cached_media=AsyncMock(return_value=sent_msg),
                             send_message=AsyncMock())
    file_data = {"file_id": "fid", "file_name": "Show S01E01.mkv", "file_size": 1}
    for warn, expected in ((False, None), (True, "abc")):
        await flt._send_cached_file(client, chat_id=1, user_id=7, file_obj_id="abc", file_data=file_data,
                                    config={}, route="r", warn=warn)
        assert auto_delete.await_args.kwargs["file_obj_id"] == expected
    assert auto_delete.await_count == 2


def test_filtered_count_over_capped_session_shows_plus():
    results = [_f(i, f"Leo 2023 {'Tamil' if i % 2 else 'Malayalam'} {i}") for i in range(300)]
    data = _session_data(results, total=1000, capped=True, flt_lang="Tamil")
    text = flt._dm_results_text(data, flt._apply_filters(results, "Tamil"), 0, 15)
    assert "150+</b> files · Tamil" in text
    data.update(total=300, capped=False)
    assert "150</b> files · Tamil" in flt._dm_results_text(data, flt._apply_filters(results, "Tamil"), 0, 15)


# ── callback_data size ──────────────────────────────────────────────────────
def test_every_dm_callback_fits_64_bytes():
    sid = "x" * 12  # secrets.token_urlsafe(9)
    data = _session_data(MIXED + _season(12), "breaking bad", flt_lang="Malayalam", flt_qual="720p")
    data["results"] = [{**f, "_id": "f" * 24} for f in data["results"]]
    for page in range(3):
        rows, *_ = flt._build_dm_rows(data, sid, page)
        for button in (b for row in rows for b in row):
            if button.callback_data:
                assert len(button.callback_data.encode()) <= 64, button.callback_data


# ── 7. button styles ────────────────────────────────────────────────────────
def test_only_back_and_next_are_coloured_like_reference_bot():
    assert flt._expired_markup("bot", "abc").inline_keyboard[0][0].style == ButtonStyle.DEFAULT
    markup = req_fsub._gates_markup(
        [{"join_request": True, "link": "https://t.me/+a", "label": "Hub"},
         {"join_request": False, "link": "https://t.me/b", "label": "Other"}], "abc")
    rows = markup.inline_keyboard
    assert all(row[0].style == ButtonStyle.DEFAULT for row in rows)
    post = {"_id": "k", "metadata": {"title": "Leo", "year": 2023}, "season": None}
    client = SimpleNamespace(me=SimpleNamespace(username="bot"))
    download = live_library.release_markup(client, post, {"languages": ["Tamil"]})
    assert download.inline_keyboard[0][0].style == ButtonStyle.DEFAULT
