"""Mini app title grouping/cleaning on real-style file names, and cold-start warm-up."""

import asyncio
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from database.search_text import normalize_file_name
from webapp import server as srv
from webapp import titles
from test_webapp_api import TOKEN, FakeStore, doc, no_tmdb, post  # noqa: F401  (no_tmdb: autouse, no TMDB network)

INTERSTELLAR = [
    "Interstellar.2014.1080p.BluRay.x264.mkv",
    "Interstellar (2014) IMAX 720p BluRay.mkv",
    "Interstellar.2014.IMAX.1080p.BRRip.mkv",
    "Interstellar IMAX 2014 1080p WEB-DL.mkv",
    "Interstellar Parte 1 2014 Dual Audio.avi",
    "Interstellar Parte 2 2014.avi",
    "Interstellar Movie 2014 720p HDRip.mkv",
    "PM.Interstellar.2014.1080p.BluRay.x264.mkv",
    "[CF] Interstellar (2014) Tamil 720p.mkv",
    "XYZ - Interstellar (2014) 480p.mkv",
    "TIF HW Interstellar 2014 Hindi 720p HEVC.mkv",
    "@ExampleChannel Interstellar 2014 720p.mkv",
    "www.TamilBlasters.cc - Interstellar (2014) 720p.mkv",
    "INTERSTELLAR.2014.480p.mkv",
]


def _groups(names):
    entries = srv._annotate([doc(i + 1, name) for i, name in enumerate(names)])
    return [(key, srv._group_title(members), len(members)) for key, members in srv.group_titles(entries)]


@pytest.mark.parametrize("stored", [False, True], ids=["raw", "stored"])
def test_interstellar_variants_are_one_title(stored):
    names = [normalize_file_name(n) if stored else n for n in INTERSTELLAR]
    assert _groups(names) == [("m:interstellar|2014", "Interstellar", len(INTERSTELLAR))]


def test_split_parts_and_tags_merge_without_a_plain_file():
    names = ["Interstellar Parte 1 2014 avi", "Interstellar Parte 2 2014 avi", "BO Interstellar 2014 mkv"]
    assert _groups(names) == [("m:interstellar|2014", "Interstellar", 3)]


@pytest.mark.parametrize("stored", [False, True], ids=["raw", "stored"])
def test_sequels_and_numbered_titles_stay_separate(stored):
    names = [
        "KGF.Chapter.1.2018.Kannada.1080p.mkv",
        "KGF Chapter 2 2022 Tamil 720p.mkv",
        "MM KGF Chapter 2 (2022) Hindi.mkv",
        "Drishyam.2013.Malayalam.720p.mkv",
        "Drishyam 2 2021 Malayalam 1080p.mkv",
        "MLM Drishyam 2 (2021) 720p.mkv",
        "Ponniyin Selvan Part 1 2022 Tamil 1080p.mkv",
        "Ponniyin Selvan Part 2 2023 Tamil 1080p.mkv",
        "Scary.Movie.2000.720p.mkv",
        "DARK Matter 2022 720p.mkv",
        "X-Men.2000.1080p.BluRay.mkv",
    ]
    names = [normalize_file_name(n) if stored else n for n in names]
    assert {key: title for key, title, _ in _groups(names)} == {
        "m:kgf chapter 1|2018": "KGF Chapter 1",
        "m:kgf chapter 2|2022": "KGF Chapter 2",
        "m:drishyam|2013": "Drishyam",
        "m:drishyam 2|2021": "Drishyam 2",
        "m:ponniyin selvan part 1|2022": "Ponniyin Selvan Part 1",
        "m:ponniyin selvan part 2|2023": "Ponniyin Selvan Part 2",
        "m:scary movie|2000": "Scary Movie",
        "m:dark matter|2022": "DARK Matter",
        "m:x men|2000": "X Men",
    }


def test_trailing_language_or_quality_word_merges_only_into_an_existing_title():
    names = ["Drishyam 2015 Hindi 720p.mkv", "Drishyam Hindi 2015 1080p.mkv", "Johnny English 2003 720p.mkv"]
    assert {key: title for key, title, _ in _groups(names)} == {
        "m:drishyam|2015": "Drishyam",
        "m:johnny english|2003": "Johnny English",
    }


@pytest.mark.parametrize("raw,expected", [
    ("Don't.Trouble.the.Trouble.2024.Telugu.1080p.mkv", "Don't Trouble the Trouble"),
    ("Can't.Hardly.Wait.1998.720p.mkv", "Can't Hardly Wait"),
    ("Ocean's.Eleven.2001.1080p.mkv", "Ocean's Eleven"),
    ("It's.a.Wonderful.Life.1946.mkv", "It's a Wonderful Life"),
    ("I'm.Still.Here.2024.720p.mkv", "I'm Still Here"),
    ("Now.You.See.Me.Now.You.Don't.2025.mkv", "Now You See Me Now You Don't"),
])
def test_apostrophes_are_rejoined_for_display(raw, expected):
    for name in (raw, normalize_file_name(raw)):
        [(key, title, _)] = _groups([name])
        assert title == expected
    assert srv.title_identity(normalize_file_name(raw))[0] == srv.title_identity(raw)[0]


@pytest.mark.parametrize("raw,expected", [
    ("l.Bethlehem.Kudumba.Unit.2026.Malayalam.HQ.HDRip.mkv", "Bethlehem Kudumba Unit"),
    ("l Sardar 2 2026 Telugu HQ HDRip 1080p mkv", "Sardar 2"),
    ("A.Quiet.Place.2018.1080p.mkv", "A Quiet Place"),
    ("I.Don't.Have.Many.Friends.2024.mkv", "I Don't Have Many Friends"),
])
def test_stray_leading_letter_dropped_but_articles_kept(raw, expected):
    assert _groups([raw])[0][1] == expected


def test_display_title_helpers():
    assert titles.display_title("Don t Breathe".split()) == "Don't Breathe"
    assert titles.display_title("DON T BREATHE".split()) == "DON'T BREATHE"
    assert titles.display_title("Agent S".split()) == "Agent S"  # a final capital S is a name
    assert titles.tidy_tokens("GKL ⚡️ Premalu") == ["Premalu"]
    assert titles.tidy_tokens("Interstellar Full Movie") == ["Interstellar"]
    assert titles.tidy_tokens("Movie") == ["Movie"]


async def test_title_key_from_a_smaller_set_finds_the_merged_group():
    # Home rows (recent files) only had the tagged file; the title search also
    # finds the plain ones, where "BO Jailer" merges into "Jailer".
    store = FakeStore(results=[doc(1, "BO Jailer 2023 Tamil 720p.mkv"), doc(2, "Jailer 2023 Tamil 1080p.mkv")])
    client = TestClient(TestServer(srv.create_app(TOKEN, store)))
    await client.start_server()
    try:
        response = await post(client, "/api/title", {"key": "m:bo jailer|2023"})
        assert response.status == 200
        assert len((await response.json())["files"]) == 2
    finally:
        await client.close()


# ── Cold start ────────────────────────────────────────────────────────────────
class _Cursor:
    def __init__(self, delay, docs):
        self.delay, self.docs = delay, docs

    def sort(self, *_a):
        return self

    def limit(self, *_a):
        return self

    def max_time_ms(self, *_a):
        return self

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        await asyncio.sleep(self.delay)
        for item in self.docs:
            yield item


class _Shard:
    def __init__(self, delay=0.0, fail=False, docs=()):
        self.delay, self.fail, self.docs, self.pings = delay, fail, list(docs), 0

    async def command(self, name):
        self.pings += 1
        await asyncio.sleep(self.delay)
        if self.fail:
            raise ConnectionError("down")
        return {"ok": 1}

    def find(self, *_a):
        return _Cursor(self.delay, self.docs)


class _Db:
    def __init__(self, shards, ops=None):
        self.dbs = self.file_cols = shards
        self.main_db = ops
        self.marked = []
        self.searches = 0

    def readable_shard_indices(self):
        return list(range(len(self.file_cols)))

    def mark_shard_reachable(self, index, reason):
        self.marked.append((index, reason))

    async def get_full_search_results(self, query):
        self.searches += 1
        return {"ranked": [], "extra": [], "capped": False}


async def test_warm_up_pings_every_shard_once_and_shortens_later_timeouts():
    db = _Db([_Shard(0.01), _Shard(fail=True), _Shard(0.02)], ops=_Shard())
    store = srv.DbStore(db)
    assert store._read_timeout() == srv.WARMUP_TIMEOUT
    assert await asyncio.gather(store.warm_up(), store.search("leo"), store.search("kgf")) == [
        2, {"results": [], "capped": False}, {"results": [], "capped": False}
    ]
    assert [s.pings for s in db.dbs] == [1, 1, 1] and db.main_db.pings == 1  # one shared ping
    assert sorted(db.marked) == [(0, "webapp_warmup"), (2, "webapp_warmup")]
    assert store._read_timeout() == srv.RECENT_TIMEOUT
    await store.search("again")
    assert db.dbs[0].pings == 1 and db.searches == 3


async def test_warm_up_that_reached_no_shard_is_retried():
    db = _Db([_Shard(fail=True)])
    store = srv.DbStore(db)
    assert await store.warm_up() == 0
    db.dbs[0].fail = False
    assert await store.warm_up() == 1
    assert db.dbs[0].pings == 2


async def test_first_recent_read_waits_longer_than_later_ones(monkeypatch):
    monkeypatch.setattr(srv, "WARMUP_TIMEOUT", 1.5)
    monkeypatch.setattr(srv, "RECENT_TIMEOUT", 1.05)
    slow = _Shard(delay=1.2, docs=[{"_id": 1, "file_name": "Leo 2023 mkv", "file_size": 1}])
    store = srv.DbStore(_Db([slow]))
    first = await store.recent()
    assert not first["partial"] and len(first["results"]) == 1   # cold: 1.5 s budget
    second = await store.recent()
    assert second["partial"] and second["results"] == []         # warm: 1.05 s budget


async def test_server_start_warms_up_and_prefetches_home_without_blocking(monkeypatch):
    async def peek(subject):
        return None

    monkeypatch.setattr(srv, "card_peek", peek)
    gate = asyncio.Event()

    class WarmStore(FakeStore):
        warmed = 0

        async def warm_up(self):
            await gate.wait()  # startup must not wait for this
            self.warmed += 1
            return 1

    store = WarmStore(recent=[doc(1, "PM Leo 2023 Tamil 1080p.mkv"), doc(2, "Leo 2023 Tamil 720p.mkv")])
    app = srv.create_app(TOKEN, store, warm_up=True)
    client = TestClient(TestServer(app))
    await client.start_server()  # returns while warm-up is still waiting
    try:
        assert store.recent_calls == 0 and not app[srv.WARMUP_KEY].done()
        gate.set()
        await app[srv.WARMUP_KEY]
        assert store.warmed == 1 and store.recent_calls == 1
        assert app[srv.HOME_KEY]["expires"] > time.monotonic()
        response = await post(client, "/api/home", {})
        assert response.status == 200 and store.recent_calls == 1   # served from the prefetch
        row = (await response.json())["rows"][0]
        assert [(t["key"], t["title"], t["count"]) for t in row["titles"]] == [("m:leo|2023", "Leo", 2)]
    finally:
        await client.close()
