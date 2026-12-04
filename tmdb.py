import os
import re
import time
import asyncio
import unicodedata
import aiohttp
import logging
from collections import OrderedDict
from dotenv import load_dotenv

# 1. Force load the .env file immediately so the key isn't blank
load_dotenv()

logger = logging.getLogger(__name__)

# In-process TTL cache keyed by the cleaned query string. TMDB metadata
# barely changes day to day, and without this every auto-post lookup for
# the same handful of trending titles (across every upload of that title,
# by any admin, at any time) would hit the live API fresh — this collapses
# that down to one real request per title per day. Bounded size (LRU) so it
# can't grow unbounded on an indexer running for hours across many titles.
_CACHE_MAXSIZE = 1000
_CACHE_TTL     = 24 * 3600  # 24h
_cache = OrderedDict()  # normalized_query -> (cached_at, result_or_None)
_session = None
_session_lock = asyncio.Lock()


def _bearer_token():
    return os.getenv("TMDB_BEARER_TOKEN") or os.getenv("TMDB_API_READ_TOKEN")


def tmdb_configured():
    return bool(_bearer_token() or os.getenv("TMDB_API_KEY"))


def _request_params(params=None):
    result = dict(params or {})
    if not _bearer_token() and os.getenv("TMDB_API_KEY"):
        result["api_key"] = os.environ["TMDB_API_KEY"]
    return result


async def start_tmdb_client():
    """Create the application-owned pooled HTTP session once."""
    global _session
    if _session is not None and not _session.closed:
        return _session
    async with _session_lock:
        if _session is not None and not _session.closed:
            return _session
        token = _bearer_token()
        if not tmdb_configured():
            return None
        connector = aiohttp.TCPConnector(
            limit=10,
            limit_per_host=5,
            ttl_dns_cache=300,
            enable_cleanup_closed=True,
        )
        timeout = aiohttp.ClientTimeout(
            total=10,
            connect=3,
            sock_connect=3,
            sock_read=7,
        )
        _session = aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            headers={"Accept": "application/json", **(
                {"Authorization": f"Bearer {token}"} if token else {}
            )},
            raise_for_status=False,
        )
        return _session


async def close_tmdb_client():
    global _session
    session, _session = _session, None
    if session is not None and not session.closed:
        await session.close()


def _cache_get(key):
    entry = _cache.get(key)
    if not entry:
        return None
    cached_at, result = entry
    if time.time() - cached_at > _CACHE_TTL:
        del _cache[key]
        return None
    _cache.move_to_end(key)
    return (result,)  # wrap so a cached "no match" (None) is distinguishable from a cache miss


def _cache_set(key, result):
    _cache[key] = (time.time(), result)
    _cache.move_to_end(key)
    if len(_cache) > _CACHE_MAXSIZE:
        _cache.popitem(last=False)  # evict least-recently-used


async def get_movie_data(query):
    cache_key = query.strip().lower()
    hit = _cache_get(cache_key)
    if hit is not None:
        return hit[0]

    ok, result = await _fetch_movie_data(query)
    if ok:
        # Only cache a genuine API response (a match, or a confirmed "TMDB
        # has nothing for this title") — never a network/API failure, or a
        # transient blip would suppress lookups for that title for a full day.
        _cache_set(cache_key, result)
    return result


async def _fetch_movie_data(query):
    """Returns (ok, result). ok=False means the call failed (missing key,
    non-200, network error) and should not be cached; ok=True covers both
    a real match and a confirmed no-results response."""
    session = await start_tmdb_client()
    if session is None:
        logger.warning("⚠️ TMDB Error: API key or access token is missing from .env!")
        return False, None
    return await _fetch_legacy_multi(session, query)


RELEASE_SEARCH_PAGES = 5


async def release_metadata(parsed, *, confirmed_id=None):
    """Type-aware metadata; ambiguity is distinct from an API outage.

    Return None only for an actual no-match. Transport/configuration failures
    raise so the durable resolver retries instead of caching a false absence.
    """
    from plugins.release_identity import choose_match, choose_spelling_variant, spelling_variant

    cache_key = ("release", parsed["identity"], confirmed_id,
                 parsed.get("season"), tuple(parsed.get("episodes", [])))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached[0]

    session = await start_tmdb_client()
    if session is None:
        raise RuntimeError("TMDB API key or access token is not configured")

    async def fetch(path, params=None):
        try:
            async with session.get(
                f"https://api.themoviedb.org/3/{path}", params=_request_params(params)
            ) as response:
                if response.status == 404:
                    return None
                if response.status != 200:
                    raise RuntimeError(f"TMDB returned HTTP {response.status}")
                return await response.json()
        except (aiohttp.ClientError, TimeoutError) as error:
            # HTTP exceptions can include the credential-bearing request URL.
            raise RuntimeError(f"TMDB request failed ({type(error).__name__})") from None

    kind = parsed["kind"]
    if kind == "tv" and parsed.get("season") is None:
        return None
    if confirmed_id is None:
        async def search(title, year=parsed.get("year")):
            params = {"query": title, "include_adult": "false"}
            if kind == "movie" and year:
                params["year"] = year
            rows, page, pages = [], 1, 1
            while page <= pages:
                data = await fetch(f"search/{kind}", {**params, "page": page})
                pages = (data or {}).get("total_pages", 1)
                # Refuse partial result sets: a later page could contain a remake.
                if not data or pages > RELEASE_SEARCH_PAGES:
                    return []
                rows += data.get("results", [])
                page += 1
            return rows

        match = choose_match(parsed, await search(parsed["title"]))
        variant = spelling_variant(parsed["title"])
        if not match and variant != parsed["title"]:
            match = choose_spelling_variant(parsed, await search(variant))
        if not match and kind == "movie" and parsed.get("year"):
            # Files are often dated a year off the release ("Salaam e Ishq 2006"
            # is a January 2007 film): one year either side, exact title only.
            for near in (int(parsed["year"]) + 1, int(parsed["year"]) - 1):
                nearby = {**parsed, "year": str(near)}
                match = choose_match(nearby, await search(parsed["title"], str(near)), exact_only=True)
                if match:
                    break
        if not match:
            return None
        confirmed_id = match["id"]
    detail = await fetch(f"{kind}/{int(confirmed_id)}")
    if not detail:
        return None
    season_data = {}
    if kind == "tv":
        season_data = await fetch(f"tv/{int(confirmed_id)}/season/{parsed['season']}")
        if not season_data:
            return None
        known = {item["episode_number"] for item in season_data.get("episodes", [])}
        if any(number not in known for number in parsed.get("episodes", [])):
            return None
    poster = season_data.get("poster_path") or detail.get("poster_path")
    result = {"id": int(confirmed_id), "kind": kind,
            "title": detail.get("title") or detail.get("name"),
            "year": (detail.get("release_date") or detail.get("first_air_date") or "")[:4],
            # Season air year for series (empty for movies). Lets the WhatsApp
            # update feed treat a new season of an old show as a current release.
            "season_year": (season_data.get("air_date") or "")[:4],
            "poster": f"https://image.tmdb.org/t/p/w500{poster}" if poster else None,
            "overview": season_data.get("overview") or detail.get("overview", ""),
            "genres": [genre["name"] for genre in detail.get("genres", [])],
            "rating": float(detail.get("vote_average") or 0)}
    _cache_set(cache_key, result)
    return result

# ── Results info card (DM card and mini app posters) ─────────────────────
# One certain match or nothing. A TMDB entry is accepted only when its
# normalized title (or original title) equals the file's title and its year
# agrees: the exact year first, otherwise one year either side. Two or more
# such entries are told apart only by the files' language tags (TMDB
# original_language); anything still ambiguous gives no card.
CARD_TTL = 24 * 3600        # a certain match
CARD_MISS_TTL = 6 * 3600    # confirmed "no certain match": new TMDB entries show up the same day
CARD_FAIL_TTL = 2 * 60      # outages/timeouts: retry soon, but not per page
CARD_TIMEOUT = 3.0          # never hold DM results longer than this
CARD_TV_VOTES = 200         # an undated series must be this well known ...
CARD_TV_LEAD = 20           # ... and have this many times the votes of any namesake
CARD_MAX_PAGES = 3          # a search with more pages cannot be checked completely
# Bump the version to drop every cached entry, misses included, at once.
_CARD_NAMESPACE = "tmdb-card-v2"

# File language tags -> TMDB original_language codes.
LANGUAGE_CODES = {
    "Malayalam": "ml", "Tamil": "ta", "Hindi": "hi",
    "Telugu": "te", "Kannada": "kn", "English": "en",
}

# Short site tags in lenticular/tortoise-shell/full-width square brackets ("【CP】").
_WIDE_TAG_RE = re.compile(r"[【〔［][^】〕］]{0,24}[】〕］]")
_ANY_BRACKET_RE = re.compile(r"[\[\](){}【】〔〕「」『』《》〈〉［］（）]")


def normalize_title(value) -> str:
    """Compare titles on letters/digits only: 'K.G.F: Chapter 2' -> 'kgfchapter2'."""
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode()
    text = text.casefold().replace("&", " and ")
    return "".join(re.findall(r"[a-z0-9]+", text))


def card_search_text(title) -> str:
    """The title as sent to TMDB search: site tags in wide brackets
    (``【CP】Chithram``) removed, and words with no Latin letters or digits
    (a channel name in another script) dropped while a Latin word remains."""
    raw = str(title or "")
    text = _WIDE_TAG_RE.sub(" ", raw)
    if not normalize_title(text):
        text = raw  # the bracket held the title itself
    words = _ANY_BRACKET_RE.sub(" ", text).split()
    latin = [word for word in words if normalize_title(word)]
    return " ".join(latin)


def _card_key(title, year, kind, langs):
    from database.local_state import stable_cache_key

    codes = ",".join(sorted(set(langs or ())))
    return stable_cache_key(kind, normalize_title(card_search_text(title)), str(year or ""), codes)


def _card_subject_ok(title, year, kind, langs):
    """Lookups need a title and a 4-digit year. An undated film needs a single
    known language (it must then be the only same-title entry in it); series
    files rarely carry a year, so those are looked up and matched strictly."""
    if kind not in ("movie", "tv") or not normalize_title(card_search_text(title)):
        return False
    if re.fullmatch(r"\d{4}", str(year or "")):
        return True
    return not year and (kind == "tv" or len(set(langs or ())) == 1)


async def peek_card(title, year, kind="movie", langs=()):
    """``(True, card_or_None)`` when cached, else ``(False, None)``. No network."""
    from database.local_state import local_state

    if not _card_subject_ok(title, year, kind, langs):
        return True, None
    cached = await local_state.get_json(_CARD_NAMESPACE, _card_key(title, year, kind, langs))
    return (False, None) if cached is None else (True, cached.get("card"))


async def lookup_card(title, year, kind="movie", langs=(), timeout=None):
    """Cached, time-bounded card lookup. Returns a card dict or None; never raises.

    ``langs`` are TMDB language codes of the files (``LANGUAGE_CODES``).
    Cost: 0 TMDB calls on a cache hit, usually one search plus one details call.
    """
    from database.local_state import local_state

    if not _card_subject_ok(title, year, kind, langs):
        return None
    key = _card_key(title, year, kind, langs)
    cached = await local_state.get_json(_CARD_NAMESPACE, key)
    if cached is not None:
        return cached.get("card")
    try:
        ok, card = await asyncio.wait_for(
            _fetch_card(str(title), str(year or ""), kind, frozenset(langs or ())),
            CARD_TIMEOUT if timeout is None else timeout,
        )
    except Exception as error:  # timeout, network, unexpected payload
        logger.warning("TMDB card lookup failed (%s)", type(error).__name__)
        ok, card = False, None
    ttl = CARD_FAIL_TTL if not ok else CARD_TTL if card else CARD_MISS_TTL
    await local_state.set_json(_CARD_NAMESPACE, key, {"card": card}, ttl=ttl)
    return card


async def _card_get(session, path, params=None):
    async with session.get(
        f"https://api.themoviedb.org/3/{path}", params=_request_params(params)
    ) as response:
        if response.status == 404:
            return None
        if response.status != 200:
            raise RuntimeError(f"TMDB returned HTTP {response.status}")
        return await response.json()


async def _search_all(session, kind, query, extra):
    """Every result of one search, or None when it has too many pages to check."""
    params = {"query": query, "include_adult": "false", **extra}
    data = await _card_get(session, f"search/{kind}", params)
    if not data:
        return []
    pages = int(data.get("total_pages") or 1)
    if pages > CARD_MAX_PAGES:
        return None  # a later page could hide a second same-title entry
    results = list(data.get("results") or [])
    for page in range(2, pages + 1):
        more = await _card_get(session, f"search/{kind}", {**params, "page": page})
        results += (more or {}).get("results") or []
    return results


def _kind_keys(kind):
    if kind == "movie":
        return "release_date", ("title", "original_title")
    return "first_air_date", ("name", "original_name")


def _item_year(item, kind):
    value = str(item.get(_kind_keys(kind)[0]) or "")[:4]
    return int(value) if value.isdigit() else None


def pick_card_match(results, want, year, kind, langs, *, need_lang=False):
    """``("ok", item)``, ``("ambiguous", None)`` or ``("none", None)``.

    ``want`` is the normalized file title, ``year`` a 4-digit string or ""
    and ``langs`` the files' TMDB language codes. Pure: no network.
    """
    _, title_keys = _kind_keys(kind)
    exact = {}
    for item in results or []:
        if item.get("id") is not None and want in {normalize_title(item.get(k)) for k in title_keys}:
            exact.setdefault(item["id"], item)
    exact = list(exact.values())
    if year:
        target = int(year)
        tiers = (
            [item for item in exact if _item_year(item, kind) == target],
            [item for item in exact if _item_year(item, kind) in (target - 1, target + 1)],
        )
    else:
        if kind == "tv" and not need_lang and exact:
            def votes(item):
                return int(item.get("vote_count") or 0)

            first, *rest = sorted(exact, key=votes, reverse=True)
            known = votes(first) >= CARD_TV_VOTES and all(votes(first) >= CARD_TV_LEAD * votes(i) for i in rest)
            local = len(langs) == 1 and any(i.get("original_language") in langs for i in rest)
            if known and not (local and first.get("original_language") not in langs):
                return "ok", first
            if known or len(langs) != 1:
                return "ambiguous", None  # dubbed copies: the languages prove nothing
        tiers, need_lang = (exact,), True
    for tier in tiers:
        if not tier:
            continue
        same_lang = [item for item in tier if item.get("original_language") in langs]
        if not need_lang and len(tier) == 1:
            return "ok", tier[0]
        if len(same_lang) == 1:
            return "ok", same_lang[0]
        return "ambiguous", None
    return "none", None


def _year_searches(kind, year, *, near=True):
    """Search parameter sets: the exact year, then the years either side."""
    param = "primary_release_year" if kind == "movie" else "first_air_date_year"
    if not year:
        return [[{}]]
    target = int(year)
    steps = [[{param: year}]]
    if near:
        steps.append([{param: str(target - 1)}, {param: str(target + 1)}])
    return steps


async def _fetch_card(title, year, kind, langs=frozenset()):
    """Returns (ok, card). ok=False is a failure (not cached for long).

    A file without an SxxEyy marker may still be a series: when the movie
    search has no same-title entry at all, the TV search is tried, and its
    match must also be in one of the files' languages.
    """
    session = await start_tmdb_client()
    if session is None:
        return False, None
    query = card_search_text(title)
    want = normalize_title(query)
    plans = [(kind, False)]
    if kind == "movie" and langs:
        plans.append(("tv", True))
    match, match_kind = None, kind
    for search_kind, need_lang in plans:
        status = "none"
        for step in _year_searches(search_kind, year, near=not need_lang):
            results = []
            for extra in step:
                found = await _search_all(session, search_kind, query, extra)
                if found is None:
                    return True, None  # too broad to be sure
                results += found
            status, match = pick_card_match(results, want, year, search_kind, langs, need_lang=need_lang)
            if status != "none":
                break
        if status == "ambiguous":
            return True, None
        if status == "ok":
            match_kind = search_kind
            break
    if match is None:
        return True, None
    kind = match_kind
    _, title_keys = _kind_keys(kind)
    detail = await _card_get(session, f"{kind}/{int(match['id'])}") or {}
    if kind == "movie":
        runtime = detail.get("runtime")
    else:
        runtime = next(iter(detail.get("episode_run_time") or []), None)
    poster = detail.get("poster_path") or match.get("poster_path")
    found_year = _item_year(match, kind)
    return True, {
        "id": int(match["id"]),
        "kind": kind,
        "title": detail.get(title_keys[0]) or match.get(title_keys[0]) or title,
        "year": str(found_year) if found_year else year,
        "rating": round(float(detail.get("vote_average") or match.get("vote_average") or 0), 1),
        "genres": [g["name"] for g in detail.get("genres") or [] if g.get("name")][:2],
        "runtime": int(runtime) if runtime else None,
        "poster": f"https://image.tmdb.org/t/p/w500{poster}" if poster else None,
    }


async def _fetch_legacy_multi(session, query):
    url = "https://api.themoviedb.org/3/search/multi"

    try:
        async with session.get(
            url,
            params=_request_params({"query": query, "include_adult": "false"}),
        ) as response:
            if response.status != 200:
                logger.warning("⚠️ TMDB Error: API returned status %s", response.status)
                return False, None

            data = await response.json()
            results = data.get("results", [])

            if not results:
                logger.debug("⚠️ TMDB Info: no results for query=%r", query)
                return True, None

            # Grab the first valid movie or TV show
            for item in results:
                if item.get("media_type") in ["movie", "tv"]:
                    title = item.get("title") or item.get("name")
                    poster_path = item.get("poster_path")
                    poster_url = f"https://image.tmdb.org/t/p/w500{poster_path}" if poster_path else None

                    overview = item.get("overview", "")
                    if len(overview) > 150:
                        overview = overview[:147] + "..."

                    rating = item.get("vote_average", 0)

                    return True, {
                        "title": title,
                        "poster": poster_url,
                        "overview": overview,
                        "rating": round(rating, 1)
                    }
        return True, None
    except Exception as error:
        logger.warning("⚠️ TMDB Network Error: %s", type(error).__name__)
        return False, None
