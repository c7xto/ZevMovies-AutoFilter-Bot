"""Zev Movies mini app API: initData auth, routes, grouping, posters, send jobs, tunnel."""

import hashlib
import hmac
import json
import time
from datetime import datetime
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer
from bson import ObjectId

from webapp import server as srv
from webapp.run_tunnel import parse_tunnel_url

TOKEN = "123456:TEST-token-for-unit-tests"
MB = 1024**2
GB = 1024**3


def make_init_data(user_id=42, *, token=TOKEN, auth_date=None, extra=None, tamper=None):
    fields = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps({"id": user_id, "first_name": "Test"}, separators=(",", ":")),
        **(extra or {}),
    }
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if tamper:
        fields.update(tamper)
    return urlencode(fields)


def oid(n):
    return ObjectId(f"{n:024x}")


def doc(n, name, size=700 * MB):
    return {"_id": oid(n), "file_name": name, "file_size": size}


class FakeStore:
    def __init__(self, results=None, recent=None, banned=(), existing=None, capped=False):
        self.results = results or []
        self.recent_docs = recent or []
        self.banned = set(banned)
        self.existing = existing
        self.capped = capped
        self.jobs = []
        self.queries = []
        self.recent_calls = 0
        self.enabled = True
        self.partial = False

    async def search(self, query):
        self.queries.append(query)
        return {"results": list(self.results), "capped": self.capped}

    async def recent(self, limit=srv.RECENT_FILES):
        self.recent_calls += 1
        return {"results": list(self.recent_docs), "capped": False, "partial": self.partial}

    async def webapp_enabled(self):
        return self.enabled

    async def total_files(self):
        return 632122

    async def existing_ids(self, ids):
        pool = self.existing if self.existing is not None else {str(d["_id"]) for d in self.results}
        return {i for i in ids if i in pool}

    async def is_banned(self, user_id):
        return user_id in self.banned

    async def insert_job(self, job):
        self.jobs.append(job)

    async def auto_delete_seconds(self):
        return 600


@pytest.fixture(autouse=True)
def no_tmdb(monkeypatch):
    """Default: nothing cached, lookups return None and are counted."""
    calls = []

    async def peek(subject):
        return srv._MISS

    async def lookup(subject):
        calls.append(subject)
        return None

    monkeypatch.setattr(srv, "card_peek", peek)
    monkeypatch.setattr(srv, "card_lookup", lookup)
    return calls


async def _client(store):
    client = TestClient(TestServer(srv.create_app(TOKEN, store)))
    await client.start_server()
    return client


async def post(client, path, body, init=None):
    headers = {} if init is False else {"X-Telegram-Init-Data": init or make_init_data()}
    return await client.post(path, json=body, headers=headers)


# ── initData ─────────────────────────────────────────────────────────────────
def test_init_data_valid():
    user = srv.verify_init_data(make_init_data(77), TOKEN)
    assert user["id"] == 77 and user["first_name"] == "Test"


def test_init_data_with_signature_field_is_hashed_like_any_field():
    assert srv.verify_init_data(make_init_data(extra={"signature": "abc"}), TOKEN)["id"] == 42


@pytest.mark.parametrize("init", [
    "",
    "garbage",
    make_init_data(token="999:other-bot"),                       # wrong bot token
    make_init_data(tamper={"user": json.dumps({"id": 1})}),      # tampered user
    make_init_data(auth_date=int(time.time()) - 23 * 3600,
                   tamper={"auth_date": str(int(time.time()))}),  # refreshed date
    make_init_data(tamper={"hash": "0" * 64}),
    make_init_data(auth_date=int(time.time()) - 24 * 3600 - 5),  # expired
    make_init_data(auth_date=int(time.time()) + 3600),           # from the future
])
def test_init_data_rejected(init):
    assert srv.verify_init_data(init, TOKEN) is None


def test_init_data_missing_hash_or_duplicate_key():
    init = make_init_data()
    without_hash = "&".join(p for p in init.split("&") if not p.startswith("hash="))
    assert srv.verify_init_data(without_hash, TOKEN) is None
    assert srv.verify_init_data(init + "&auth_date=1", TOKEN) is None


async def test_non_ascii_hash_is_401_not_500():
    init = make_init_data(tamper={"hash": "é" * 64})
    assert srv.verify_init_data(init, TOKEN) is None
    client = await _client(FakeStore())
    try:
        resp = await post(client, "/api/search", {"query": "leo"}, init=init)
        assert resp.status == 401
    finally:
        await client.close()


# ── Auth on every route ──────────────────────────────────────────────────────
@pytest.mark.parametrize("method,path", [
    ("POST", "/api/search"), ("POST", "/api/home"), ("POST", "/api/title"), ("POST", "/api/send"),
    ("GET", "/api/search"), ("GET", "/api/title"), ("POST", "/api/unknown"), ("GET", "/api"),
])
@pytest.mark.parametrize("init", [None, "bad", make_init_data(auth_date=1)])
async def test_api_requires_auth(method, path, init):
    store = FakeStore(results=[doc(1, "Leo 2023 Tamil 1080p.mkv")], recent=[doc(1, "Leo 2023.mkv")])
    client = await _client(store)
    try:
        headers = {"X-Telegram-Init-Data": init} if init else {}
        resp = await client.request(method, path, json={"query": ""}, headers=headers)
        assert resp.status == 401
        assert await resp.json() == {"error": "auth"}
        assert store.jobs == [] and store.queries == []
    finally:
        await client.close()


async def test_static_page_loads_without_auth():
    client = await _client(FakeStore())
    try:
        resp = await client.get("/")
        assert resp.status == 200 and "Zev Movies" in await resp.text()
        assert (await client.get("/index.html")).status == 200
    finally:
        await client.close()


async def test_dev_fixtures_are_not_served():
    assert (srv.ROOT / "dev_fixtures" / "home.json").is_file()
    assert not (srv.STATIC_DIR / "fixtures").exists()
    client = await _client(FakeStore())
    try:
        for path in ("/fixtures/home.json", "/dev_fixtures/home.json", "/static/../dev_fixtures/home.json",
                     "/%2e%2e/dev_fixtures/home.json"):
            assert (await client.get(path)).status == 404, path
    finally:
        await client.close()


def test_front_end_dev_mode_and_posters_are_local_only():
    js = (srv.STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "const DEV = LOCAL && (qs.has('dev') || !IN_TG);" in js
    assert "fetch(`../dev_fixtures/" in js and "fetch(`fixtures/" not in js
    assert "src.startsWith('https://image.tmdb.org/')" in js
    assert "/^https:\\/\\//.test(src)" not in js
    assert "data.error === 'disabled'" in js and "Temporarily unavailable" in js


async def test_disabled_webapp_gets_503():
    store = FakeStore(results=[doc(1, "Leo 2023.mkv")])
    store.enabled = False
    client = await _client(store)
    try:
        resp = await post(client, "/api/search", {"query": "leo"})
        assert resp.status == 503 and await resp.json() == {"error": "disabled"}
        assert store.queries == []
        assert (await post(client, "/api/search", {"query": "leo"}, init="bad")).status == 401
        store.enabled = True
        assert (await post(client, "/api/search", {"query": "leo"})).status == 200
    finally:
        await client.close()


async def test_db_store_caches_webapp_enabled_for_a_minute(monkeypatch):
    reads = []
    config = {"webapp_enabled": False, "auto_delete_time": 900}

    async def find_one(*_args, **_kwargs):
        reads.append(1)
        return dict(config)

    class _Db:
        config_col = type("C", (), {"find_one": staticmethod(find_one)})()

    now = [1000.0]
    monkeypatch.setattr(srv.time, "time", lambda: now[0])
    store = srv.DbStore(_Db())
    assert await store.webapp_enabled() is False
    assert await store.auto_delete_seconds() == 900 and len(reads) == 1
    config["webapp_enabled"] = True
    now[0] += srv.CONFIG_TTL - 1
    assert await store.webapp_enabled() is False and len(reads) == 1
    now[0] += 2
    assert await store.webapp_enabled() is True and len(reads) == 2


async def test_banned_user_gets_403():
    client = await _client(FakeStore(banned={42}))
    try:
        resp = await post(client, "/api/search", {"query": "leo"})
        assert resp.status == 403
    finally:
        await client.close()


# ── Search: grouping, facets, paging ─────────────────────────────────────────
async def test_search_groups_files_and_reports_facets():
    results = [
        doc(1, "KGF Chapter 2 2022 Tamil 1080p.mkv", 2 * GB),
        doc(2, "KGF.Chapter.2.(2022).Malayalam.720p.mkv", 1 * GB),
        doc(3, "KGF Chapter 1 2018 Hindi 480p.mkv"),
        doc(4, "Dark S01E02 English 720p.mkv"),
        doc(5, "Dark S01E01 English 1080p.mkv"),
    ]
    client = await _client(FakeStore(results=results))
    try:
        resp = await post(client, "/api/search", {"query": "kgf", "lang": None, "quality": None})
        data = await resp.json()
        assert resp.status == 200
        keys = [t["key"] for t in data["titles"]]
        assert keys == ["m:kgf chapter 2|2022", "m:kgf chapter 1|2018", "s:dark|"]
        first = data["titles"][0]
        assert first["title"] == "KGF Chapter 2" and first["year"] == 2022 and first["kind"] == "movie"
        assert first["count"] == 2
        assert first["langs"] == ["Malayalam", "Tamil"] and first["qualities"] == ["1080p", "720p"]
        assert first["poster"] is None and first["rating"] is None
        assert data["titles"][2]["kind"] == "series" and data["titles"][2]["count"] == 2
        assert data["facets"]["langs"] == ["Malayalam", "Tamil", "Hindi", "English"]
        assert data["facets"]["qualities"] == ["1080p", "720p", "480p"]
        assert data["total"] == 3 and data["next"] is None and data["total_capped"] is False

        resp = await post(client, "/api/search", {"query": "kgf", "lang": "Tamil", "quality": None})
        data = await resp.json()
        assert [t["key"] for t in data["titles"]] == ["m:kgf chapter 2|2022"]
        assert data["titles"][0]["count"] == 1
        assert data["facets"]["langs"] == ["Malayalam", "Tamil", "Hindi", "English"]  # full set
    finally:
        await client.close()


async def test_search_pages_24_titles_and_caches_the_query():
    results = [doc(i, f"Film Number{i:02d} {1990 + i} Tamil 720p.mkv") for i in range(30)]
    store = FakeStore(results=results, capped=True)
    client = await _client(store)
    try:
        page1 = await (await post(client, "/api/search", {"query": "film"})).json()
        assert len(page1["titles"]) == 24 and page1["next"] == 24
        assert page1["total"] == 30 and page1["total_capped"] is True
        page2 = await (await post(client, "/api/search", {"query": "film", "offset": 24})).json()
        assert len(page2["titles"]) == 6 and page2["next"] is None
        assert not {t["key"] for t in page1["titles"]} & {t["key"] for t in page2["titles"]}
        assert store.queries == ["film"]  # second page served from the cache
    finally:
        await client.close()


async def test_empty_query_lists_recently_added():
    recent = [doc(9, "Newest Film 2024 Tamil 1080p.mkv"), doc(8, "Older Film 2020 Hindi 720p.mkv")]
    store = FakeStore(results=[doc(1, "Other 2000.mkv")], recent=recent)
    client = await _client(store)
    try:
        data = await (await post(client, "/api/search", {"query": "  "})).json()
        assert [t["title"] for t in data["titles"]] == ["Newest Film", "Older Film"]
        assert store.queries == []
    finally:
        await client.close()


@pytest.mark.parametrize("body", [
    {"query": "leo", "lang": "Klingon"},
    {"query": "leo", "quality": "8K"},
    {"query": "leo", "offset": -1},
    {"query": "leo", "offset": "24"},
    {"query": 5},
    {"query": "x" * 500},
])
async def test_search_rejects_bad_input(body):
    client = await _client(FakeStore())
    try:
        assert (await post(client, "/api/search", body)).status == 400
    finally:
        await client.close()


async def test_every_uncached_title_gets_one_lookup(monkeypatch, no_tmdb):
    results = [doc(i, f"Movie Title{i:02d} {1990 + i} Tamil 720p.mkv") for i in range(24)]
    cached = {"Movie Title00": {"poster": "https://image.tmdb.org/t/p/w500/a.jpg", "rating": 7.5}}

    async def peek(subject):
        return cached.get(subject[0], srv._MISS)

    monkeypatch.setattr(srv, "card_peek", peek)
    client = await _client(FakeStore(results=results))
    try:
        data = await (await post(client, "/api/search", {"query": "movie"})).json()
        first = next(t for t in data["titles"] if t["title"] == "Movie Title00")
        assert first["poster"] == "https://image.tmdb.org/t/p/w342/a.jpg" and first["rating"] == 7.5
        assert len(no_tmdb) == 23 and len(set(no_tmdb)) == 23  # all but the cached one
        assert all(kind == "movie" and year and langs == ("ta",) for _, year, kind, langs in no_tmdb)
    finally:
        await client.close()


async def test_undated_or_mixed_titles_get_no_poster_lookup(no_tmdb):
    results = [doc(1, "Some Film Tamil 720p.mkv"), doc(2, "Some Film Hindi 480p.mkv")]
    client = await _client(FakeStore(results=results))
    try:
        data = await (await post(client, "/api/search", {"query": "some film"})).json()
        assert data["titles"][0]["key"] == "m:some film|"
        assert no_tmdb == []
    finally:
        await client.close()


# ── Search kind filter + home rows ───────────────────────────────────────────
async def test_search_kind_filter():
    recent = [doc(1, "Dark S01E01 English 720p.mkv"), doc(2, "Leo 2023 Tamil 1080p.mkv")]
    client = await _client(FakeStore(recent=recent))
    try:
        data = await (await post(client, "/api/search", {"query": "", "kind": "series"})).json()
        assert [t["key"] for t in data["titles"]] == ["s:dark|"]
        data = await (await post(client, "/api/search", {"query": "", "kind": "movie"})).json()
        assert [t["key"] for t in data["titles"]] == ["m:leo|2023"]
        assert (await post(client, "/api/search", {"query": "", "kind": "anime"})).status == 400
    finally:
        await client.close()


async def test_home_rows_featured_and_cache(monkeypatch, no_tmdb):
    recent = (
        [doc(100 + i, f"Mal Film{i:02d} {1990 + i} Malayalam 720p.mkv") for i in range(15)]
        + [doc(200, "Tamil Film 2021 Tamil 1080p.mkv"), doc(201, "Dark S01E01 English 720p.mkv")]
    )
    with_poster = {"Mal Film01", "Tamil Film"}

    async def peek(subject):
        if subject[0] in with_poster:
            return {"poster": "https://image.tmdb.org/t/p/w500/p.jpg", "rating": 7.0}
        return None  # cached "no certain match"

    monkeypatch.setattr(srv, "card_peek", peek)
    store = FakeStore(recent=recent)
    client = await _client(store)
    try:
        resp = await post(client, "/api/home", {})
        data = await resp.json()
        assert resp.status == 200 and data["total_files"] == 632122
        assert [t["title"] for t in data["featured"]] == ["Mal Film01", "Tamil Film"]
        assert all(t["poster"].endswith("/w342/p.jpg") for t in data["featured"])
        rows = {row["id"]: row for row in data["rows"]}
        assert list(rows) == ["lang:Malayalam", "lang:Tamil", "lang:English", "kind:series"]  # no Hindi
        assert rows["lang:Malayalam"]["label"] == "New in Malayalam"
        assert len(rows["lang:Malayalam"]["titles"]) == srv.HOME_ROW_MAX
        assert rows["kind:series"]["label"] == "Series"
        assert [t["key"] for t in rows["kind:series"]["titles"]] == ["s:dark|"]
        assert no_tmdb == []  # everything was already cached

        store.recent_docs = []
        srv_app_cache = await (await post(client, "/api/home", {})).json()
        assert srv_app_cache == data and store.recent_calls == 1  # served from the 10-min cache
    finally:
        await client.close()


async def test_home_looks_up_every_shown_title_once(no_tmdb):
    recent = [doc(i, f"Movie Title{i:02d} {1990 + i} Malayalam 720p.mkv") for i in range(30)]
    client = await _client(FakeStore(recent=recent))
    try:
        data = await (await post(client, "/api/home", {})).json()
        assert data["featured"] == []
        shown = {t["title"] for row in data["rows"] for t in row["titles"]}
        assert {subject[0] for subject in no_tmdb} >= shown  # rows included, not only the first N
        assert len(set(no_tmdb)) == len(no_tmdb)
    finally:
        await client.close()


@pytest.mark.parametrize("recent,partial", [([], False), ([doc(1, "Leo 2023 Tamil 1080p.mkv")], True)])
async def test_empty_or_partial_home_is_cached_briefly(recent, partial, monkeypatch):
    async def peek(subject):
        return None  # nothing left to look up

    monkeypatch.setattr(srv, "card_peek", peek)
    store = FakeStore(recent=recent)
    store.partial = partial
    app = srv.create_app(TOKEN, store)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        assert (await post(client, "/api/home", {})).status == 200
        left = app[srv.HOME_KEY]["expires"] - time.monotonic()
        assert 0 < left <= srv.HOME_SHORT_TTL
        await srv._results(app, "")
        assert store.recent_calls == (2 if partial else 1)  # a partial read is not reused
    finally:
        await client.close()


async def test_store_fetches_are_bounded_and_identical_queries_shared():
    import asyncio

    release = asyncio.Event()
    running = {"now": 0, "max": 0}

    class SlowStore(FakeStore):
        async def search(self, query):
            self.queries.append(query)
            running["now"] += 1
            running["max"] = max(running["max"], running["now"])
            await release.wait()
            running["now"] -= 1
            return {"results": [doc(1, f"{query} 2020.mkv")], "capped": False}

    store = SlowStore()
    app = srv.create_app(TOKEN, store)
    same = [asyncio.ensure_future(srv._results(app, "leo")) for _ in range(5)]
    others = [asyncio.ensure_future(srv._results(app, f"film{i}")) for i in range(12)]
    for _ in range(5):
        await asyncio.sleep(0)
    assert running["max"] == srv.STORE_CONCURRENCY
    release.set()
    results = await asyncio.gather(*same, *others)
    assert store.queries.count("leo") == 1 and len(store.queries) == 13
    assert all(r is results[0] for r in results[:5])
    assert app[srv.INFLIGHT_KEY] == {}


# ── Title ────────────────────────────────────────────────────────────────────
async def test_title_long_key_is_accepted_up_to_sane_bounds():
    words = " ".join(f"word{i}" for i in range(20))
    store = FakeStore(results=[doc(1, f"{words} 2020 720p.mkv")])
    client = await _client(store)
    try:
        assert (await post(client, "/api/title", {"key": f"m:{words}|2020"})).status == 200
        too_many = " ".join(f"w{i}" for i in range(srv.TITLE_KEY_MAX_WORDS + 1))
        assert (await post(client, "/api/title", {"key": f"m:{too_many}|2020"})).status == 400
        assert (await post(client, "/api/title", {"key": f"m:{'a' * 257}|2020"})).status == 400
    finally:
        await client.close()


async def test_title_files_follow_bot_order(monkeypatch):
    results = [
        doc(1, "Dark S01E03 English 720p.mkv"),
        doc(2, "Dark S01E01 English 720p.mkv"),
        doc(3, "Dark S01E01 English.srt", 50 * 1024),
        doc(4, "Dark S02E01 English 720p.mkv"),
        doc(5, "Dark S01E02 English 720p.mkv"),
        doc(6, "Darkest Movie 2019 Tamil 720p.mkv"),
    ]
    client = await _client(FakeStore(results=results))
    try:
        data = await (await post(client, "/api/title", {"key": "s:dark|", "season": None})).json()
        assert data["seasons"] == [1, 2]
        assert [(f["season"], f["episode"]) for f in data["files"]] == [(1, 1), (1, 2), (1, 3), (2, 1), (1, 1)]
        assert data["files"][-1]["subtitle"] is True
        first = data["files"][0]
        assert first["id"] == str(oid(2)) and first["lang"] == "English" and first["quality"] == "720p"
        assert first["label"].startswith("[700.00 MB] Dark S01E01")
        assert data["info"] is None

        data = await (await post(client, "/api/title", {"key": "s:dark|", "season": 2})).json()
        assert [f["id"] for f in data["files"]] == [str(oid(4))]
    finally:
        await client.close()


async def test_title_movie_files_largest_first_with_info(monkeypatch):
    results = [
        doc(1, "KGF Chapter 2 2022 Tamil 720p.mkv", 1 * GB),
        doc(2, "KGF Chapter 2 2022 Tamil 1080p.mkv", 2 * GB),
        doc(3, "KGF Chapter 1 2018 Tamil 1080p.mkv", 3 * GB),
    ]
    card = {"id": 7, "kind": "movie", "title": "K.G.F: Chapter 2", "year": "2022", "rating": 8.2,
            "genres": ["Action"], "runtime": 168, "poster": "https://image.tmdb.org/t/p/w500/k.jpg"}
    seen = []

    async def lookup(subject):
        seen.append(subject)
        return card

    async def overview(kind, tmdb_id):
        return "Rocky rises."

    monkeypatch.setattr(srv, "card_lookup", lookup)
    monkeypatch.setattr(srv, "tmdb_overview", overview)
    store = FakeStore(results=results)
    client = await _client(store)
    try:
        resp = await post(client, "/api/title", {"key": "m:kgf chapter 2|2022"})
        data = await resp.json()
        assert [f["id"] for f in data["files"]] == [str(oid(2)), str(oid(1))]
        assert data["seasons"] == []
        assert seen == [("KGF Chapter 2", "2022", "movie", ("ta",))]
        assert data["info"] == {"title": "K.G.F: Chapter 2", "year": 2022, "kind": "movie", "rating": 8.2,
                                "genres": ["Action"], "overview": "Rocky rises.",
                                "poster": "https://image.tmdb.org/t/p/w500/k.jpg", "runtime": 168}
        assert store.queries == ["kgf chapter 2 2022", "kgf chapter 2"]
    finally:
        await client.close()


@pytest.mark.parametrize("body,status", [
    ({"key": "kgf"}, 400),
    ({"key": "x:kgf|2022"}, 400),
    ({"key": "m:kgf|2022", "season": "1"}, 400),
    ({"key": "m:nothing here|2022"}, 404),
])
async def test_title_bad_or_unknown_key(body, status):
    client = await _client(FakeStore(results=[doc(1, "KGF 2018.mkv")]))
    try:
        assert (await post(client, "/api/title", body)).status == status
    finally:
        await client.close()


# ── Send ─────────────────────────────────────────────────────────────────────
async def test_send_writes_one_job():
    results = [doc(i, f"Film {i} 2020.mkv") for i in range(1, 4)]
    store = FakeStore(results=results)
    client = await _client(store)
    try:
        ids = [str(oid(1)), str(oid(2)).upper(), str(oid(1))]
        resp = await post(client, "/api/send", {"ids": ids}, init=make_init_data(555))
        assert resp.status == 200
        assert await resp.json() == {"queued": 2, "delete_after": 600, "message": "Sent to your chat"}
        (job,) = store.jobs
        assert set(job) == {"_id", "user_id", "file_ids", "created_at", "state", "attempts"}
        assert isinstance(job["_id"], ObjectId) and job["user_id"] == 555
        assert type(job["user_id"]) is int and isinstance(job["created_at"], datetime)
        assert all(type(i) is str for i in job["file_ids"])
        assert job["file_ids"] == [str(oid(1)), str(oid(2))]
        assert job["state"] == "queued" and job["attempts"] == 0
        assert job["created_at"].tzinfo is not None
    finally:
        await client.close()


@pytest.mark.parametrize("ids", [
    [],
    None,
    "0" * 24,
    [str(oid(i)) for i in range(11)],
    ["not-an-object-id"],
    [str(oid(1)), 5],
    [str(oid(99))],             # well-formed but unknown
])
async def test_send_validation(ids):
    store = FakeStore(results=[doc(i, f"Film {i}.mkv") for i in range(11)])
    client = await _client(store)
    try:
        assert (await post(client, "/api/send", {"ids": ids})).status == 400
        assert store.jobs == []
    finally:
        await client.close()


async def test_send_rate_limit():
    store = FakeStore(results=[doc(1, "Film 2020.mkv")])
    client = await _client(store)
    try:
        for _ in range(srv.RATE_LIMITS["send"]):
            assert (await post(client, "/api/send", {"ids": [str(oid(1))]})).status == 200
        resp = await post(client, "/api/send", {"ids": [str(oid(1))]})
        assert resp.status == 429
        body = await resp.json()
        assert body["error"] == "slow_down" and 1 <= body["retry_after"] <= 60
        other = await post(client, "/api/send", {"ids": [str(oid(1))]}, init=make_init_data(7))
        assert other.status == 200
    finally:
        await client.close()


def test_rate_limiter_window():
    now = [1000.0]
    limiter = srv.RateLimiter(clock=lambda: now[0])
    assert [limiter.hit(1, "search", 2) for _ in range(3)] == [0, 0, 60]
    now[0] += 60.5
    assert limiter.hit(1, "search", 2) == 0


# ── Grouping helper ──────────────────────────────────────────────────────────
def test_title_identity_keys():
    assert srv.title_identity("KGF.Chapter.2.2022.Tamil.1080p.mkv")[0] == "m:kgf chapter 2|2022"
    assert srv.title_identity("Breaking Bad S01E01 2008 720p.mkv")[0] == "s:breaking bad|2008"
    assert srv.title_identity("Breaking.Bad.S02E05.720p.mkv")[0] == "s:breaking bad|"


# ── Tunnel ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("line,url", [
    ("2026-11-29T10:00:00Z INF |  https://lucky-cat-runs-fast.trycloudflare.com                    |",
     "https://lucky-cat-runs-fast.trycloudflare.com"),
    ("INF Requesting new quick Tunnel on trycloudflare.com...", None),
    ("ERR failed to reach https://api.trycloudflare.com/tunnel", None),
    ("INF Registered tunnel connection connIndex=0", None),
    ("", None),
])
def test_parse_tunnel_url(line, url):
    assert parse_tunnel_url(line) == url


class _FakeProcess:
    def __init__(self, lines):
        self.returncode = None
        self._lines = lines

        async def _stdout():
            for line in self._lines:
                yield line.encode()

        self.stdout = _stdout()

    async def wait(self):
        self.returncode = 0
        return 0


@pytest.mark.parametrize("write_ok", [True, False])
async def test_tunnel_saves_url_then_clears_it_on_exit(monkeypatch, caplog, write_ok):
    import asyncio
    import logging

    from webapp import run_tunnel

    started = []

    async def fake_exec(*args, **_kwargs):
        started.append(args)
        return _FakeProcess(["INF |  https://lucky-cat.trycloudflare.com  |", "INF bye"])

    writes = []

    async def save(url):
        writes.append(url)
        return write_ok

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    caplog.set_level(logging.INFO, logger="webapp.tunnel")
    assert await run_tunnel.run_once(save=save) == 0
    assert "http://127.0.0.1:8080" in started[0]
    if write_ok:
        assert writes == ["https://lucky-cat.trycloudflare.com", ""]
        assert "webapp_url cleared" in caplog.text
    else:
        assert writes == ["https://lucky-cat.trycloudflare.com"]  # never saved: nothing to clear
        assert "webapp_url not saved" in caplog.text


# ── Diagnostics beacon, gate link, caching ───────────────────────────────────
async def test_diag_beacon_needs_no_auth_and_logs_only_whitelisted_fields(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="webapp")
    store = FakeStore()
    client = await _client(store)
    try:
        body = {"reason": "sdk_missing", "sdk_loaded": False, "has_initdata": True, "platform": "android",
                "version": "8.0", "status": None, "user": "secret-name", "initData": "query_id=x"}
        resp = await client.post("/api/diag", data=json.dumps(body), headers={"Content-Type": "text/plain"})
        assert resp.status == 204
        line = next(r.getMessage() for r in caplog.records if "webapp_diag" in r.getMessage())
        assert line == ("webapp_diag reason=sdk_missing status=None sdk_loaded=False has_initdata=True "
                        "platform=android version=8.0")
        assert "secret" not in caplog.text and "query_id" not in caplog.text
        weird = {"reason": "auth_rejected", "status": 401, "platform": "<script>", "version": "x" * 99}
        assert (await client.post("/api/diag", json=weird)).status == 204
        assert ("reason=auth_rejected status=401 sdk_loaded=None has_initdata=None platform=None version=None"
                in caplog.text)
        assert store.queries == [] and store.jobs == []
    finally:
        await client.close()


@pytest.mark.parametrize("payload,status", [
    (b'{"reason": "hello"}', 400),
    (b"[1, 2]", 400),
    (b"not json", 400),
    (json.dumps({"reason": "network_error", "pad": "x" * 600}).encode(), 413),
])
async def test_diag_rejects_unknown_reasons_and_large_bodies(payload, status):
    client = await _client(FakeStore())
    try:
        assert (await client.post("/api/diag", data=payload)).status == status
    finally:
        await client.close()


async def test_diag_is_rate_limited_per_ip_silently(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="webapp")
    client = await _client(FakeStore())
    try:
        for _ in range(srv.DIAG_PER_IP + 3):
            resp = await client.post("/api/diag", json={"reason": "network_error"},
                                     headers={"CF-Connecting-IP": "203.0.113.7"})
            assert resp.status == 204
        await client.post("/api/diag", json={"reason": "network_error"}, headers={"CF-Connecting-IP": "203.0.113.8"})
        logged = [r for r in caplog.records if "webapp_diag" in r.getMessage()]
        assert len(logged) == srv.DIAG_PER_IP + 1  # the second IP still gets through
        assert "203.0.113" not in caplog.text
    finally:
        await client.close()


async def test_other_api_routes_still_need_auth_next_to_diag():
    client = await _client(FakeStore())
    try:
        assert (await client.post("/api/diagnostics", json={"reason": "sdk_missing"})).status == 401
        assert (await client.post("/api/diag/x", json={"reason": "sdk_missing"})).status == 401
    finally:
        await client.close()


@pytest.mark.parametrize("username,injected", [
    ("MovieHubBot", True), ("", False), ('x"><script>', False), ("abc", False),
])
async def test_index_carries_bot_username_for_the_gate_link(username, injected):
    store = FakeStore()

    async def bot_username():
        return username

    store.bot_username = bot_username
    client = await _client(store)
    try:
        resp = await client.get("/")
        html = await resp.text()
        assert resp.status == 200 and resp.headers["Cache-Control"] == "no-cache"
        assert ('<body data-bot="MovieHubBot">' in html) is injected
        assert ("<body>" in html) is not injected
        assert "<script>" not in html.split("<body", 1)[1].split(">", 1)[0]
    finally:
        await client.close()


async def test_index_without_username_source_still_loads():
    store = FakeStore()  # no bot_username method at all

    async def broken():
        raise RuntimeError("db down")

    client = await _client(store)
    try:
        assert "<body>" in await (await client.get("/")).text()
        store.bot_username = broken
        assert (await client.get("/")).status == 200
    finally:
        await client.close()


async def test_static_files_are_revalidated_and_api_is_not_cached():
    client = await _client(FakeStore())
    try:
        for path in ("/app.js", "/app.css", "/app.js?v=2"):
            resp = await client.get(path)
            assert resp.status == 200 and resp.headers["Cache-Control"] == "no-cache", path
        resp = await post(client, "/api/home", {})
        assert resp.headers["Cache-Control"] == "no-store"
    finally:
        await client.close()


async def test_db_store_reads_bot_username_from_config():
    async def find_one(_query, projection):
        assert projection.get("bot_username") == 1
        return {"bot_username": "MovieHubBot"}

    class _Db:
        config_col = type("C", (), {"find_one": staticmethod(find_one)})()

    assert await srv.DbStore(_Db()).bot_username() == "MovieHubBot"


async def test_page_shows_the_configured_name(monkeypatch):
    monkeypatch.setenv("BOT_NAME", "My <Cinema> Club")
    client = await _client(FakeStore())
    try:
        page = await (await client.get("/")).text()
        assert "<title>My &lt;Cinema&gt; Club</title>" in page and "MY <b>" in page
        assert "Zev" not in page and "ZEV" not in page and "<Cinema>" not in page
    finally:
        await client.close()


def test_page_survives_a_blocked_telegram_sdk():
    html = (srv.STATIC_DIR / "index.html").read_text(encoding="utf-8")
    sdk = next(line for line in html.splitlines() if "telegram-web-app.js" in line and "<script" in line)
    assert 'id="tg-sdk"' in sdk and " async" in sdk and "tgSdkFailed" in sdk
    assert 'src="app.js?v=' in html and 'href="app.css?v=' in html  # old cached copies are not reused
    assert 'id="gate-link"' in html and "🎬 Movies button" in html
    js = (srv.STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "hp.get('tgWebAppData')" in js and "'X-Telegram-Init-Data': INIT" in js
    for reason in ("sdk_missing", "no_initdata", "auth_rejected", "network_error", "sdk_fallback"):
        assert f"'{reason}'" in js and reason in srv.DIAG_REASONS
