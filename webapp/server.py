"""Zev Movies mini app server.

Every ``/api`` route requires Telegram WebApp ``initData`` except
``/api/diag`` (a small client beacon that is only logged); the static page
loads without it. Movie databases are only read; the only write is one job
document per "send" in the operations DB collection ``webapp_send_jobs``.

Run from the repository root:  python -m webapp.server
"""

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time
from collections import Counter, OrderedDict, deque
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web
from bson import ObjectId
from dotenv import load_dotenv

import tmdb
from database.local_state import local_state, stable_cache_key
from plugins.filter import (
    FILTER_LANGUAGES,
    QUALITIES,
    _SERIES_RE,
    _display_title,
    _file_button_label,
    _file_languages,
    _file_quality,
    _is_series,
    _is_subtitle,
    _series_sort_key,
    _sort_results,
    _subtitles_last,
    clean_query,
    extract_attributes,
)
from plugins.log_safety import install_log_redaction
from plugins.workload import WorkloadRejected, validate_search_query
from webapp import titles

logger = logging.getLogger("webapp")

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
HOST, PORT = "127.0.0.1", 8080

INIT_DATA_MAX_AGE = 24 * 3600
INIT_DATA_MAX_CHARS = 4096
PAGE_SIZE = 24
MAX_OFFSET = 5000
TITLE_FILES_MAX = 300
SEND_MAX = 10
RECENT_FILES = 1000             # newest files scanned for the empty-query view / home rows
HOME_LANGS = ("Malayalam", "Tamil", "Hindi", "English")
HOME_ROW_MAX = 12
FEATURED_MAX = 6
FEATURED_CANDIDATES = 24        # newest titles checked for a certain poster
HOME_TTL = 600                  # whole /api/home response, same for every user
HOME_SHORT_TTL = 60             # while posters are still being filled in
RESULTS_TTL = 120               # seconds a query's ordered file list is reused
RESULTS_CACHE_SIZE = 64
TMDB_LOOKUP_CONCURRENCY = 4     # card lookups running at once (shared by all requests)
TMDB_REQUEST_WAIT = 3.5         # a request waits this long; slower lookups finish in the background
TMDB_BACKGROUND_TIMEOUT = 12.0  # one card lookup (a few searches + details), then a short retry TTL
TMDB_MAX_QUEUED = 200           # lookups running or waiting at once; beyond that, later requests ask
TMDB_LOOKUP_TIMEOUT = 3.0
RATE_LIMITS = {"search": 30, "home": 30, "title": 30, "send": 6}   # per user per minute
RATE_WINDOW = 60.0
JOBS_COLLECTION = "webapp_send_jobs"
JOB_TTL_SECONDS = 24 * 3600
CONFIG_TTL = 60                 # bot_config (webapp_enabled, auto_delete_time) reuse
STORE_CONCURRENCY = 8           # multi-shard store fetches running at once
TITLE_KEY_MAX_WORDS = 30
RECENT_TIMEOUT = 4.0            # per-shard newest-files read once the shards are open
WARMUP_TIMEOUT = 12.0           # first reads/pings: opening an Atlas M0 connection is slow
DIAG_MAX_BYTES = 512
DIAG_PER_IP = 6                 # logged beacons per client IP per minute
DIAG_GLOBAL = 120               # logged beacons per minute in total
DIAG_REASONS = frozenset({
    "sdk_missing", "no_initdata", "auth_rejected", "network_error", "server_error", "sdk_fallback",
})

_OID_RE = re.compile(r"[0-9a-fA-F]{24}")
_KEY_RE = re.compile(r"([ms]):([^|]{1,256})\|(\d{4})?")
_USERNAME_RE = re.compile(r"[A-Za-z0-9_]{5,32}")
_DIAG_TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]{1,24}")


# ── Telegram initData ────────────────────────────────────────────────────────
def verify_init_data(init_data: str, bot_token: str, *, max_age=INIT_DATA_MAX_AGE, now=None):
    """Telegram WebApp initData check; returns the user dict or None.

    data-check-string = sorted ``key=value`` lines (all fields except
    ``hash``); secret = HMAC_SHA256(key="WebAppData", msg=bot_token).
    """
    if not init_data or not bot_token or len(init_data) > INIT_DATA_MAX_CHARS:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    data = dict(pairs)
    if len(data) != len(pairs):
        return None  # duplicated keys are never produced by Telegram
    received = data.pop("hash", "")
    if not received:
        return None
    check_string = "\n".join(f"{key}={data[key]}" for key in sorted(data))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), received.lower().encode()):
        return None
    try:
        auth_date = int(data.get("auth_date", ""))
        user = json.loads(data.get("user", ""))
        user_id = int(user["id"])
    except (ValueError, TypeError, KeyError):
        return None
    now = time.time() if now is None else now
    if now - auth_date > max_age or auth_date - now > 300:
        return None
    if user_id <= 0:
        return None
    return {**user, "id": user_id}


# ── Rate limiting (in memory) ────────────────────────────────────────────────
class RateLimiter:
    def __init__(self, window=RATE_WINDOW, clock=time.monotonic):
        self.window, self.clock = window, clock
        self._hits = {}

    def hit(self, user_id, scope, limit) -> int:
        """0 when allowed, otherwise seconds until the next slot."""
        now = self.clock()
        hits = self._hits.setdefault((user_id, scope), deque())
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        if len(hits) >= limit:
            return max(1, math.ceil(hits[0] + self.window - now))
        hits.append(now)
        if len(self._hits) > 20000:
            cutoff = now - self.window
            self._hits = {k: v for k, v in self._hits.items() if v and v[-1] > cutoff}
        return 0


# ── Grouping ─────────────────────────────────────────────────────────────────
def title_identity(file_name: str):
    """``(key, title, year, kind)`` for a file, or None when no title is left.

    Same title/year extraction the bot's card rule uses: movies by the
    display title + year, series by the name before the SxxEyy marker; then
    the mini app's own clean-up (``webapp.titles.tidy_tokens``). Variants
    across files are merged later by ``titles.merge_variants``.
    """
    identity = _identity_tokens(file_name)
    if identity is None:
        return None
    tokens, year, kind = identity
    words = titles.key_words(tokens)
    return f"{kind[0]}:{' '.join(words)}|{year}", titles.display_title(tokens), year, kind


def _identity_tokens(file_name):
    if _is_series(file_name):
        marker = _SERIES_RE.search(file_name)
        title, year = _display_title(file_name[: marker.start()])
        year = year or _display_title(file_name)[1]
        kind = "series"
    else:
        title, year = _display_title(file_name)
        kind = "movie"
    tokens = titles.tidy_tokens(title)
    if not titles.key_words(tokens):
        return None
    return tokens, year, kind


def _annotate(docs):
    """Pre-compute title identity, languages and quality once per file."""
    entries = []
    for doc in docs:
        name = doc.get("file_name", "") or ""
        identity = _identity_tokens(name)
        if identity is None:
            continue
        tokens, year, kind = identity
        entries.append({
            "doc": doc, "tokens": tokens, "year": year, "kind": kind,
            "langs": _file_languages(name), "quality": _file_quality(name),
        })
    titles.merge_variants(entries)  # sets "key", "own_key" and "title"
    for entry in entries:
        del entry["tokens"]
    return entries


def group_titles(entries):
    """Ordered groups (first appearance wins) of annotated files."""
    groups = OrderedDict()
    for entry in entries:
        groups.setdefault(entry["key"], []).append(entry)
    return list(groups.items())


def _year_int(year):
    return int(year) if year and str(year).isdigit() else None


def _present(order, values):
    found = set(values)
    return [item for item in order if item in found]


def _group_title(entries):
    return Counter(entry["title"] for entry in entries).most_common(1)[0][0]


def _subject(entries):
    """TMDB subject ``(title, year, kind, langs)`` of one title group, or None.

    The group already is one title, kind and year (``titles.merge_variants``),
    so its cleaned title is what TMDB is asked for; ``tmdb.lookup_card``
    then accepts only an exact-title entry whose year agrees. ``langs`` are
    the files' TMDB language codes, used to tell same-title entries apart.
    """
    videos = [entry for entry in entries if not _is_subtitle(entry["doc"])]
    if not videos:
        return None
    title, year = _group_title(videos), videos[0]["year"] or ""
    kind = "tv" if videos[0]["kind"] == "series" else "movie"
    langs = tuple(sorted({tmdb.LANGUAGE_CODES[lang] for e in videos for lang in e["langs"]
                          if lang in tmdb.LANGUAGE_CODES}))
    if not tmdb._card_subject_ok(title, year, kind, langs):
        return None
    return title, year, kind, langs


# ── TMDB cards (cached; every shown title gets a lookup) ─────────────────────
_MISS = object()
_LOOKUPS = {}           # subject -> running lookup task (shared by requests)
_LOOKUP_SLOTS = {}      # event loop -> semaphore bounding concurrent lookups


async def card_peek(subject):
    """The card already cached by ``tmdb.lookup_card`` (process memory), or _MISS."""
    hit, card = await tmdb.peek_card(*subject)
    return card if hit else _MISS


async def card_lookup(subject):
    if not tmdb.tmdb_configured():
        return None
    return await tmdb.lookup_card(*subject, timeout=TMDB_BACKGROUND_TIMEOUT)


async def _guarded_lookup(subject):
    loop = asyncio.get_running_loop()
    slots = _LOOKUP_SLOTS.get(loop)
    if slots is None:
        _LOOKUP_SLOTS.clear()  # a semaphore belongs to one event loop
        slots = _LOOKUP_SLOTS[loop] = asyncio.Semaphore(TMDB_LOOKUP_CONCURRENCY)
    async with slots:
        try:
            return await card_lookup(subject)
        except Exception as error:
            logger.warning("Poster lookup skipped (%s)", type(error).__name__)
            return None


def _start_lookup(subject):
    """The running lookup for ``subject``, started if needed. It keeps running
    (and fills the cache) after the request that started it stops waiting."""
    task = _LOOKUPS.get(subject)
    if task is None or task.get_loop() is not asyncio.get_running_loop():
        task = asyncio.ensure_future(_guarded_lookup(subject))
        _LOOKUPS[subject] = task
        task.add_done_callback(lambda done, key=subject: _LOOKUPS.pop(key, None)
                               if _LOOKUPS.get(key) is done else None)
    return task


async def _await_lookups(tasks, timeout):
    """Results of the lookups that finished within ``timeout`` (others go on)."""
    if tasks:
        await asyncio.wait(set(tasks.values()), timeout=timeout)
    return {subject: task.result() for subject, task in tasks.items()
            if task.done() and not task.cancelled()}


async def cards_for(subjects, stats=None):
    """Cached cards for every subject; uncached ones are all looked up
    (bounded concurrency) and the request waits at most TMDB_REQUEST_WAIT.

    ``stats["skipped"]`` counts lookups still running, left for a later request.
    """
    known = {}
    pending = {}
    queued_out = 0
    for subject in dict.fromkeys(s for s in subjects if s is not None):
        card = await card_peek(subject)
        if card is not _MISS:
            known[subject] = card
        elif subject in _LOOKUPS or len(_LOOKUPS) < TMDB_MAX_QUEUED:
            pending[subject] = _start_lookup(subject)
        else:
            queued_out += 1  # backlog full: a later request asks again
    done = await _await_lookups(pending, TMDB_REQUEST_WAIT)
    known.update(done)
    if stats is not None:
        stats["skipped"] = len(pending) - len(done) + queued_out
    return [known.get(subject) if subject is not None else None for subject in subjects]


async def tmdb_overview(kind, tmdb_id):
    """Plot text for the title page (the shared card has none). Cached 24 h."""
    cache_key = stable_cache_key(kind, int(tmdb_id))
    cached = await local_state.get_json("webapp-overview", cache_key)
    if cached is not None:
        return cached.get("text", "")
    ok, text = False, ""
    try:
        session = await tmdb.start_tmdb_client()
        if session is not None:
            detail = await asyncio.wait_for(
                tmdb._card_get(session, f"{kind}/{int(tmdb_id)}"), TMDB_LOOKUP_TIMEOUT
            )
            ok, text = True, str((detail or {}).get("overview") or "")
    except Exception as error:
        logger.warning("Overview lookup failed (%s)", type(error).__name__)
    await local_state.set_json(
        "webapp-overview", cache_key, {"text": text}, ttl=tmdb.CARD_TTL if ok else tmdb.CARD_FAIL_TTL
    )
    return text


# ── Data access (read-only movie DBs, one ops collection written) ────────────
class DbStore:
    def __init__(self, database):
        self.db = database
        self._ttl_index_ready = False
        self._config = (0.0, {})
        self._answered = False      # a movie shard has answered at least once
        self._warm_task = None

    def _read_timeout(self):
        return RECENT_TIMEOUT if self._answered else WARMUP_TIMEOUT

    async def warm_up(self):
        """Open (ping) every movie shard and the operations DB; shared by callers.

        Returns how many movie shards answered. A run where none did is not
        kept, so the next caller tries again.
        """
        if self._warm_task is None:
            self._warm_task = asyncio.ensure_future(self._ping_all())
        task = self._warm_task
        try:
            answered = await asyncio.shield(task)
        except Exception:
            answered = 0
        if not answered and self._warm_task is task:
            self._warm_task = None
        return answered

    async def _ping_all(self):
        async def _ping(database, label, index=None):
            try:
                async with asyncio.timeout(WARMUP_TIMEOUT):
                    await database.command("ping")
            except Exception as error:
                logger.warning("Warm-up %s failed (%s)", label, type(error).__name__)
                return False
            mark = getattr(self.db, "mark_shard_reachable", None)
            if index is not None and mark is not None:
                mark(index, "webapp_warmup")
            return True

        dbs = list(getattr(self.db, "dbs", []) or [])
        pings = [_ping(database, f"Cluster {i + 1}", i) for i, database in enumerate(dbs)]
        if getattr(self.db, "main_db", None) is not None:
            pings.append(_ping(self.db.main_db, "operations DB"))
        results = await asyncio.gather(*pings)
        answered = sum(results[: len(dbs)])
        if answered:
            self._answered = True
        return answered

    async def search(self, query):
        """Every match (count cap) in the bot's order; slim documents."""
        if not self._answered:
            # Cold start: the bot's per-shard search timeout is shorter than
            # opening an Atlas connection, so open them first (shared, bounded).
            await self.warm_up()
        data = await self.db.get_full_search_results(query)

        def _order():
            seen = set()
            return _subtitles_last(
                _sort_results(data.get("ranked") or [], seen, query)
                + _sort_results(data.get("extra") or [], seen, query)
            )

        ordered = await asyncio.to_thread(_order)
        return {
            "results": [_slim(doc) for doc in ordered],
            "capped": bool(data.get("capped")),
            "partial": bool(data.get("incomplete")),
        }

    async def recent(self, limit=RECENT_FILES):
        """Newest files across readable shards (``_id`` order).

        ``partial`` is True when a shard failed, so callers do not cache it long.
        """
        projection = {"file_name": 1, "file_size": 1}
        timeout = self._read_timeout()  # longer until a shard has answered once

        async def _fetch(index):
            try:
                async with asyncio.timeout(timeout):
                    cursor = (
                        self.db.file_cols[index].find({}, projection)
                        .sort("_id", -1).limit(limit).max_time_ms(int((timeout - 1) * 1000))
                    )
                    return [doc async for doc in cursor]
            except Exception as error:
                logger.warning("Recent files Cluster %s skipped (%s)", index + 1, type(error).__name__)
                return None

        shards = await asyncio.gather(*(_fetch(i) for i in self.db.readable_shard_indices()))
        if any(docs is not None for docs in shards):
            self._answered = True
        merged = sorted((doc for docs in shards if docs for doc in docs), key=lambda d: d["_id"], reverse=True)
        return {
            "results": [_slim(doc) for doc in merged[:limit]],
            "capped": False,
            "partial": any(docs is None for docs in shards),
        }

    async def existing_ids(self, ids):
        docs = await asyncio.gather(*(self.db.get_file(file_id) for file_id in ids))
        return {file_id for file_id, doc in zip(ids, docs) if doc}

    async def total_files(self):
        return await self.db.get_total_files()

    async def is_banned(self, user_id):
        return await self.db.is_banned(user_id)

    async def insert_job(self, job):
        collection = self.db.main_db[JOBS_COLLECTION]
        if not self._ttl_index_ready:
            try:
                await collection.create_index(
                    "created_at", expireAfterSeconds=JOB_TTL_SECONDS, name="created_at_ttl"
                )
                await collection.create_index([("state", 1), ("created_at", 1)], name="state_created")
                self._ttl_index_ready = True
            except Exception as error:
                logger.warning("TTL index for %s not created (%s)", JOBS_COLLECTION, type(error).__name__)
        await collection.insert_one(job)

    async def _bot_config(self):
        """The fields of bot_config the API uses, re-read at most every CONFIG_TTL s."""
        fetched_at, config = self._config
        if time.time() - fetched_at > CONFIG_TTL:
            try:
                config = await self.db.config_col.find_one(
                    {"_id": "bot_config"}, {"auto_delete_time": 1, "webapp_enabled": 1, "bot_username": 1}
                ) or {}
            except Exception:
                pass  # keep the last value
            self._config = (time.time(), config)
        return config

    async def auto_delete_seconds(self):
        try:
            return int((await self._bot_config()).get("auto_delete_time", 300))
        except (TypeError, ValueError):
            return 300

    async def webapp_enabled(self):
        return bool((await self._bot_config()).get("webapp_enabled", True))

    async def bot_username(self):
        """The bot's @username, stored in bot_config by plugins/webapp_jobs.py."""
        return str((await self._bot_config()).get("bot_username") or "")


def _slim(doc):
    return {
        "_id": doc["_id"],
        "file_name": doc.get("file_name", "") or "",
        "file_size": int(doc.get("file_size", 0) or 0),
    }


# ── App ──────────────────────────────────────────────────────────────────────
TOKEN_KEY = web.AppKey("bot_token", str)
STORE_KEY = web.AppKey("store", object)
LIMITER_KEY = web.AppKey("limiter", RateLimiter)
CACHE_KEY = web.AppKey("results_cache", OrderedDict)
HOME_KEY = web.AppKey("home_cache", dict)
INFLIGHT_KEY = web.AppKey("inflight", dict)
SLOTS_KEY = web.AppKey("store_slots", asyncio.Semaphore)
WARMUP_KEY = web.AppKey("warm_up_task", asyncio.Task)
UPKEEP_KEY = web.AppKey("upkeep_task", asyncio.Task)
USER_KEY = web.RequestKey("user_id", int)


def _json(payload, status=200, **headers):
    return web.json_response(payload, status=status, headers={"Cache-Control": "no-store", **headers})


def _bad(error="bad_request", status=400):
    return _json({"error": error}, status)


@web.middleware
async def api_guard(request, handler):
    if not request.path.startswith("/api") or request.path == "/api/diag":
        return await handler(request)
    user = verify_init_data(
        request.headers.get("X-Telegram-Init-Data", ""), request.app[TOKEN_KEY]
    )
    if user is None:
        return _bad("auth", 401)
    user_id = user["id"]
    try:
        enabled = await request.app[STORE_KEY].webapp_enabled()
    except Exception as error:
        logger.warning("webapp_enabled check failed (%s)", type(error).__name__)
        enabled = True
    if not enabled:
        return _bad("disabled", 503)
    scope = request.path.rsplit("/", 1)[-1]
    if scope in RATE_LIMITS and request.method == "POST":
        retry_after = request.app[LIMITER_KEY].hit(user_id, scope, RATE_LIMITS[scope])
        if retry_after:
            return _json({"error": "slow_down", "retry_after": retry_after}, 429,
                         **{"Retry-After": str(retry_after)})
    try:
        banned = await request.app[STORE_KEY].is_banned(user_id)
    except Exception as error:
        logger.warning("Ban check failed (%s)", type(error).__name__)
        return _bad("unavailable", 503)
    if banned:
        return _bad("banned", 403)
    request[USER_KEY] = user_id
    try:
        return await handler(request)
    except web.HTTPException as error:
        return _bad("not_found" if error.status == 404 else "bad_request", error.status)
    except Exception as error:
        logger.error("API %s failed (%s)", scope, type(error).__name__, exc_info=True)
        return _bad("server", 500)


async def _body(request):
    try:
        body = await request.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


async def _results(app, query):
    """Annotated, ordered files for a query ('' = recently added), cached.

    Identical queries already being fetched share one fetch.
    """
    cache = app[CACHE_KEY]
    hit = cache.get(query)
    if hit and hit[0] > time.monotonic():
        cache.move_to_end(query)
        return hit[1]
    inflight = app[INFLIGHT_KEY]
    task = inflight.get(query)
    if task is None:
        task = asyncio.ensure_future(_fetch_results(app, query))
        inflight[query] = task

        def _done(finished, query=query):
            if inflight.get(query) is finished:
                del inflight[query]
            if not finished.cancelled():
                finished.exception()  # retrieved: no "never retrieved" warning

        task.add_done_callback(_done)
    return await asyncio.shield(task)  # one caller leaving does not cancel the others


async def _fetch_results(app, query):
    store = app[STORE_KEY]
    async with app[SLOTS_KEY]:
        data = await (store.search(query) if query else store.recent())
    entries = await asyncio.to_thread(_annotate, data["results"])
    value = {"entries": entries, "capped": bool(data.get("capped")), "partial": bool(data.get("partial"))}
    if not value["partial"]:  # a shard failed: let the next request try again
        cache = app[CACHE_KEY]
        cache[query] = (time.monotonic() + RESULTS_TTL, value)
        cache.move_to_end(query)
        while len(cache) > RESULTS_CACHE_SIZE:
            cache.popitem(last=False)
    return value


def _normalize_query(raw):
    if not isinstance(raw, str):
        raise WorkloadRejected("query")
    if not raw.strip():
        return ""
    return validate_search_query(clean_query(raw))


def _filter(entries, lang=None, quality=None, kind=None):
    return [
        e for e in entries
        if (lang is None or lang in e["langs"])
        and (quality is None or e["quality"] == quality)
        and (kind is None or e["kind"] == kind)
    ]


def _title_obj(key, members, card):
    poster = (card or {}).get("poster")
    return {
        "key": key,
        "title": _group_title(members),
        "year": _year_int(members[0]["year"]),
        "kind": members[0]["kind"],
        "poster": poster.replace("/t/p/w500/", "/t/p/w342/") if poster else None,
        "rating": (card or {}).get("rating") or None,
        "langs": _present(FILTER_LANGUAGES, (lang for e in members for lang in e["langs"])),
        "qualities": _present(QUALITIES, (e["quality"] for e in members)),
        "count": len(members),
    }


async def search(request):
    body = await _body(request)
    if body is None:
        return _bad()
    lang, quality, offset = body.get("lang"), body.get("quality"), body.get("offset", 0)
    kind = body.get("kind")
    if lang is not None and lang not in FILTER_LANGUAGES:
        return _bad()
    if quality is not None and quality not in QUALITIES:
        return _bad()
    if kind is not None and kind not in ("movie", "series"):
        return _bad()
    if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= MAX_OFFSET:
        return _bad()
    try:
        query = _normalize_query(body.get("query") or "")
    except WorkloadRejected:
        return _bad("bad_query")

    data = await _results(request.app, query)
    entries = data["entries"]
    facets = {
        "langs": _present(FILTER_LANGUAGES, (lang_ for e in entries for lang_ in e["langs"])),
        "qualities": _present(QUALITIES, (e["quality"] for e in entries)),
    }
    groups = group_titles(_filter(entries, lang, quality, kind))
    page = groups[offset: offset + PAGE_SIZE]
    cards = await cards_for([_subject(members) for _, members in page])
    titles = [_title_obj(key, members, card) for (key, members), card in zip(page, cards)]
    end = offset + PAGE_SIZE
    return _json({
        "titles": titles,
        "next": end if end < len(groups) else None,
        "total": len(groups),
        "total_capped": data["capped"],
        "facets": facets,
    })


def _home_rows(entries):
    """``(id, label, groups)`` per row, recently added order, empty rows dropped."""
    specs = [(f"lang:{lang}", f"New in {lang}", {"lang": lang}) for lang in HOME_LANGS]
    specs.append(("kind:series", "Series", {"kind": "series"}))
    rows = []
    for row_id, label, criteria in specs:
        groups = group_titles(_filter(entries, **criteria))[:HOME_ROW_MAX]
        if groups:
            rows.append((row_id, label, groups))
    return rows


async def _build_home(app):
    """Home payload and how long it may be cached."""
    store = app[STORE_KEY]
    recent = await _results(app, "")
    entries = recent["entries"]
    candidates = group_titles(entries)[:FEATURED_CANDIDATES]
    rows = _home_rows(entries)
    subjects = [_subject(m) for _, m in candidates] + [
        _subject(m) for _, _, groups in rows for _, m in groups
    ]
    stats = {}
    cards = await cards_for(subjects, stats)
    by_key = {}
    for (key, members), card in zip(
        candidates + [g for _, _, groups in rows for g in groups], cards
    ):
        by_key[key] = _title_obj(key, members, card)
    featured = [by_key[key] for key, _ in candidates if by_key[key]["poster"]][:FEATURED_MAX]
    try:
        total_files = int(await store.total_files())
    except Exception as error:
        logger.warning("Total file count unavailable (%s)", type(error).__name__)
        total_files = None
    payload = {
        "featured": featured,
        "rows": [
            {"id": row_id, "label": label, "titles": [by_key[key] for key, _ in groups]}
            for row_id, label, groups in rows
        ],
        "total_files": total_files,
    }
    # Posters left for later requests, nothing found or a failed read: keep the
    # cache short so the full page appears soon.
    short = stats.get("skipped") or not rows or recent["partial"] or total_files is None
    return payload, HOME_SHORT_TTL if short else HOME_TTL


async def _cached_home(app):
    state = app[HOME_KEY]
    async with state["lock"]:
        if state["expires"] <= time.monotonic():
            payload, ttl = await _build_home(app)
            state.update(value=payload, expires=time.monotonic() + ttl)
        return state["value"]


async def home(request):
    if await _body(request) is None:
        return _bad()
    return _json(await _cached_home(request.app))


async def _warm_up(app):
    """Open the database connections, then fill the /api/home cache."""
    try:
        warm = getattr(app[STORE_KEY], "warm_up", None)
        if warm is not None:
            logger.info("Warm-up: %s movie shard(s) answered", await warm())
        await _cached_home(app)
        logger.info("Warm-up: home prefetched")
    except asyncio.CancelledError:
        raise
    except Exception as error:
        logger.warning("Warm-up failed (%s)", type(error).__name__)


async def _start_warm_up(app):
    app[WARMUP_KEY] = asyncio.ensure_future(_warm_up(app))  # startup does not wait


async def _stop_warm_up(app):
    task = app.get(WARMUP_KEY)
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _file_row(doc):
    name = doc.get("file_name", "")
    language, quality = extract_attributes(name)
    season = episode = None
    if _is_series(name):
        sort_key = _series_sort_key(doc)
        if sort_key[0] == 0:
            season, episode = sort_key[2] or None, sort_key[3] or None
    return {
        "id": str(doc["_id"]),
        "label": _file_button_label(doc, max_width=120),
        "size": int(doc.get("file_size", 0) or 0),
        "lang": None if language == "Other" else language,
        "quality": None if quality == "Other" else quality,
        "season": season,
        "episode": episode,
        "subtitle": _is_subtitle(doc),
    }


async def title(request):
    body = await _body(request)
    if body is None:
        return _bad()
    key, season = body.get("key"), body.get("season")
    match = _KEY_RE.fullmatch(key) if isinstance(key, str) else None
    if not match:
        return _bad()
    if season is not None and (not isinstance(season, int) or isinstance(season, bool) or not 0 <= season <= 999):
        return _bad()
    words, year = match.group(2), match.group(3) or ""
    # Keys come from real file names, so allow longer titles than a typed search.
    query = " ".join(f"{words} {year}".split())
    if not query or len(words.split()) > TITLE_KEY_MAX_WORDS:
        return _bad()
    data = await _results(request.app, query)
    entries = list(data["entries"])
    if year:
        # Yearless copies merged into this dated title are not found by a
        # "<name> <year>" search, so add the words-only results too.
        seen = {str(e["doc"].get("_id")) for e in entries}
        extra = await _results(request.app, " ".join(words.split()))
        entries += [e for e in extra["entries"] if str(e["doc"].get("_id")) not in seen]
    # A key made from a smaller result set (home rows) may have been merged
    # into a shorter title here ("PM Interstellar" -> "Interstellar").
    keys = {key} | {e["key"] for e in entries if e["own_key"] == key}
    members = [e for e in entries if e["key"] in keys]
    if not members:
        return _bad("not_found", 404)

    docs = _sort_results([e["doc"] for e in members])
    rows = [_file_row(doc) for doc in docs]
    is_series = members[0]["kind"] == "series"
    seasons = sorted({r["season"] for r in rows if r["season"]}) if is_series else []
    if season is not None:
        rows = [r for r in rows if r["season"] == season]

    info = None
    subject = _subject(members)
    if subject is not None:
        card = await card_peek(subject)
        if card is _MISS:
            done = await _await_lookups({subject: _start_lookup(subject)}, TMDB_REQUEST_WAIT)
            card = done.get(subject)
        if card:
            info = {
                "title": card.get("title"),
                "year": _year_int(card.get("year")),
                "kind": "series" if card.get("kind") == "tv" else "movie",
                "rating": card.get("rating") or None,
                "genres": card.get("genres") or [],
                "overview": await tmdb_overview(card["kind"], card["id"]) if card.get("id") else "",
                "poster": card.get("poster"),
                "runtime": card.get("runtime"),
            }
    return _json({"info": info, "seasons": seasons, "files": rows[:TITLE_FILES_MAX]})


async def send(request):
    body = await _body(request)
    if body is None:
        return _bad()
    ids = body.get("ids")
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= SEND_MAX
        or not all(isinstance(i, str) and _OID_RE.fullmatch(i) for i in ids)
    ):
        return _bad()
    ids = list(dict.fromkeys(i.lower() for i in ids))
    store = request.app[STORE_KEY]
    if set(ids) - await store.existing_ids(ids):
        return _bad("not_found")
    job = {
        "_id": ObjectId(),
        "user_id": request[USER_KEY],
        "file_ids": ids,
        "created_at": datetime.now(timezone.utc),
        "state": "queued",
        "attempts": 0,
    }
    await store.insert_job(job)
    return _json({
        "queued": len(ids),
        "delete_after": await store.auto_delete_seconds(),
        "message": "Sent to your chat",
    })


def _client_ip(request):
    """Visitor IP: cloudflared connects from loopback and forwards it in CF-Connecting-IP."""
    remote = request.remote or ""
    if remote in ("127.0.0.1", "::1"):
        remote = request.headers.get("CF-Connecting-IP", "") or remote
    return remote[:64]


def _diag_token(value, pattern=_DIAG_TOKEN_RE):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


async def diag(request):
    """Unauthenticated beacon: why the page could not reach the API.

    Only whitelisted, non-personal fields are logged (no IP, no initData);
    nothing is stored. Rate-limited per IP and in total; over the limit the
    beacon is dropped silently.
    """
    if request.content_length is not None and request.content_length > DIAG_MAX_BYTES:
        return _bad("too_large", 413)
    raw = await request.content.read(DIAG_MAX_BYTES + 1)
    if len(raw) > DIAG_MAX_BYTES:
        return _bad("too_large", 413)
    try:
        body = json.loads(raw)
    except ValueError:
        return _bad()
    if not isinstance(body, dict) or body.get("reason") not in DIAG_REASONS:
        return _bad()
    limiter = request.app[LIMITER_KEY]
    if limiter.hit(f"ip:{_client_ip(request)}", "diag", DIAG_PER_IP) or limiter.hit("*", "diag", DIAG_GLOBAL):
        return web.Response(status=204)
    status = body.get("status")
    if not (isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599):
        status = None
    flag = lambda key: body.get(key) if isinstance(body.get(key), bool) else None  # noqa: E731
    logger.info(
        "webapp_diag reason=%s status=%s sdk_loaded=%s has_initdata=%s platform=%s version=%s",
        body["reason"], status, flag("sdk_loaded"), flag("has_initdata"),
        _diag_token(body.get("platform")), _diag_token(body.get("version")),
    )
    return web.Response(status=204)


async def index(request):
    """index.html with the bot's name, and its username for the "open the bot" link (when known)."""
    html = await asyncio.to_thread((STATIC_DIR / "index.html").read_text, encoding="utf-8")
    name = os.getenv("BOT_NAME", "").strip() or "Zev Movies"
    first, _, rest = (escape(word) for word in name.upper().partition(" "))
    html = html.replace("ZEV <b>MOVIES</b>", f"{first} <b>{rest}</b>").replace("Zev Movies", escape(name))
    username = ""
    get_username = getattr(request.app[STORE_KEY], "bot_username", None)
    if get_username is not None:
        try:
            username = await get_username() or ""
        except Exception as error:
            logger.warning("Bot username unavailable (%s)", type(error).__name__)
    if _USERNAME_RE.fullmatch(username):
        html = html.replace("<body>", f'<body data-bot="{username}">', 1)
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})


async def _revalidate_static(request, response):
    """Static files: revalidate on every load (cheap 304s) so a fix to app.js
    reaches Telegram's webview at once instead of after heuristic caching."""
    if not request.path.startswith("/api") and "Cache-Control" not in response.headers:
        response.headers["Cache-Control"] = "no-cache"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")


def create_app(bot_token, store, *, limiter=None, warm_up=False):
    app = web.Application(middlewares=[api_guard], client_max_size=16 * 1024)
    if warm_up:
        app.on_startup.append(_start_warm_up)
        app.on_shutdown.append(_stop_warm_up)
    app[TOKEN_KEY] = bot_token
    app[STORE_KEY] = store
    app[LIMITER_KEY] = limiter or RateLimiter()
    app[CACHE_KEY] = OrderedDict()
    app[HOME_KEY] = {"lock": asyncio.Lock(), "expires": 0.0, "value": None}
    app[INFLIGHT_KEY] = {}
    app[SLOTS_KEY] = asyncio.Semaphore(STORE_CONCURRENCY)
    app.on_response_prepare.append(_revalidate_static)
    app.router.add_post("/api/diag", diag)
    app.router.add_post("/api/search", search)
    app.router.add_post("/api/home", home)
    app.router.add_post("/api/title", title)
    app.router.add_post("/api/send", send)
    app.router.add_get("/", index)
    # Only webapp/static is served; dev fixtures live in webapp/dev_fixtures
    # and are never reachable through this server.
    app.router.add_static("/", STATIC_DIR, follow_symlinks=False)
    return app


async def _start_upkeep(app):
    app[UPKEEP_KEY] = asyncio.create_task(app[STORE_KEY].db.run_upkeep())


async def _stop_upkeep(app):
    app[UPKEEP_KEY].cancel()


async def _close_tmdb(_app):
    await tmdb.close_tmdb_client()


def main():
    load_dotenv(ROOT.parent / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    install_log_redaction()
    bot_token = os.getenv("BOT_TOKEN")
    if not bot_token:
        raise SystemExit("BOT_TOKEN is not set")
    from database.db import db

    if db.main_db is None:
        raise SystemExit("Operations database is not configured")
    app = create_app(bot_token, DbStore(db), warm_up=True)
    app.on_startup.append(_start_upkeep)
    app.on_shutdown.append(_stop_upkeep)
    app.on_cleanup.append(_close_tmdb)
    web.run_app(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
