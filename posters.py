"""Poster and details for release posts when TMDB has none.

Sources are asked in order; the first certain match gives each detail, and
later sources only fill what is still missing. "Closest match" is kept safe: the kind (film or series) and year must agree, numbers in the
title must be the same ("Part 2" never gets Part 1's poster), an undated
series needs the exact title, and two equally good titles give nothing.

Only public pages are read, without any login. Apart from TVMaze and
Wikipedia these are undocumented endpoints: one that changes or refuses is
skipped.

    python posters.py "Some Show S01E01.mkv"     # try the sources by hand
"""

import asyncio
import html
import json
import logging
import re
import time
from urllib.parse import quote

import aiohttp
from rapidfuzz import fuzz

from plugins.release_identity import _match_key, spelling_variant

logger = logging.getLogger(__name__)

SOURCE_TIMEOUT = 8
TOTAL_TIMEOUT = 35
MIN_RATIO = 90
_CACHE_TTL = 6 * 3600
_CACHE_MAX = 500
_cache: dict[str, tuple[float, dict]] = {}
_HEADERS = {"User-Agent": "release-poster-lookup/1.0", "Accept": "application/json"}


def _row(title, year, kind, url, *, overview="", genres=(), rating=0, rating_source=""):
    overview = html.unescape(re.sub(r"<[^>]+>", "", str(overview or ""))).strip()
    return {"title": str(title or ""), "year": str(year or "")[:4], "kind": kind, "poster": url or None,
            "overview": overview, "genres": [str(g) for g in genres or () if g],
            "rating": float(rating or 0), "rating_source": rating_source if rating else ""}


def _score(parsed, row) -> float:
    """0 when the row is not certainly this title, else how close it is."""
    if row["kind"] != parsed["kind"]:
        return 0
    want, have = parsed["year"], row["year"]
    if want and have and abs(int(want) - int(have)) > (0 if parsed["kind"] == "movie" else 1):
        return 0
    same_year = bool(want and have)
    key, name = _match_key(spelling_variant(parsed["title"])), _match_key(spelling_variant(row["title"]))
    if not key or not name:
        return 0
    if key == name:
        # An undated film name alone says nothing; a series has its season too.
        return 100 if same_year or (parsed["kind"] == "tv" and " " in key) else 0
    if not same_year or re.findall(r"\d+", key) != re.findall(r"\d+", name)[: len(re.findall(r"\d+", key))]:
        return 0
    if len(key.split()) >= 3 and name.startswith(key + " "):
        return 95
    if re.findall(r"\d+", key) != re.findall(r"\d+", name):
        return 0
    ratio = fuzz.ratio(key, name)
    return ratio if ratio >= MIN_RATIO and len(key) >= 8 else 0


def choose_row(parsed, rows) -> dict | None:
    scored = sorted(((_score(parsed, row), row) for row in rows), key=lambda item: -item[0])
    best = [row for score, row in scored if score and score == scored[0][0]]
    return best[0] if len(best) == 1 else None


async def _imdb(session, title):
    async with session.get(f"https://v3.sg.media-imdb.com/suggestion/x/{quote(title)}.json") as response:
        data = json.loads(await response.text()) if response.status == 200 else {}
    kinds = {"movie": "movie", "tvMovie": "movie", "tvSeries": "tv", "tvMiniSeries": "tv"}
    return [
        _row(item.get("l"), item.get("y"), kinds.get(item.get("qid")),
             ((item.get("i") or {}).get("imageUrl") or "").replace("._V1_.jpg", "._V1_QL75_UX780_.jpg"))
        for item in data.get("d", [])
    ]


async def _justwatch(session, title):
    query = (
        "query S($q:String!){popularTitles(country:IN,first:8,filter:{searchQuery:$q}){edges{node{objectType "
        'content(country:IN,language:"en"){title originalReleaseYear posterUrl shortDescription '
        'genres{translation(language:"en")} scoring{imdbScore}}}}}}'
    )
    async with session.post(
        "https://apis.justwatch.com/graphql", json={"query": query, "variables": {"q": title}}
    ) as response:
        data = json.loads(await response.text()) if response.status == 200 else {}
    rows = []
    for edge in ((data.get("data") or {}).get("popularTitles") or {}).get("edges", []):
        node, content = edge["node"], edge["node"]["content"]
        path = (content.get("posterUrl") or "").replace("{profile}", "s718").replace("{format}", "jpg")
        rows.append(_row(content.get("title"), content.get("originalReleaseYear"),
                         {"MOVIE": "movie", "SHOW": "tv"}.get(node.get("objectType")),
                         path and "https://images.justwatch.com" + path,
                         overview=content.get("shortDescription"),
                         genres=[genre.get("translation") for genre in content.get("genres") or []],
                         rating=(content.get("scoring") or {}).get("imdbScore"), rating_source="IMDb"))
    return rows


async def _tvmaze(session, title):
    async with session.get("https://api.tvmaze.com/search/shows", params={"q": title}) as response:
        data = json.loads(await response.text()) if response.status == 200 else []
    return [
        _row(show.get("name"), show.get("premiered"), "tv", (show.get("image") or {}).get("original"),
             overview=show.get("summary"), genres=show.get("genres"),
             rating=(show.get("rating") or {}).get("average"), rating_source="TVMaze")
        for show in (item["show"] for item in data)
    ]


async def _etvwin(session, title):
    async with session.get(
        "https://prodetvapi.etvwin.com/api/videos/contents/search", params={"search": title}
    ) as response:
        data = json.loads(await response.text()) if response.status == 200 else {}
    rows = []
    for item in data.get("data") or []:
        images = {image.get("imageType"): image.get("imageUrl") for image in item.get("images") or []}
        rows.append(_row(item.get("contentName"), item.get("releasedAt"), {"Series": "tv", "Movie": "movie"}.get(item.get("contentType")),
                         images.get("verticalWithTitle") or images.get("horizontalWithTitle"),
                         overview=item.get("description"),
                         genres=[genre.get("genreName") for genre in item.get("genres") or []]))
    return rows


async def _wikipedia(session, title):
    async with session.get("https://en.wikipedia.org/w/api.php", params={
        "action": "query", "format": "json", "generator": "search", "gsrlimit": "5", "gsrsearch": title,
        "prop": "pageimages|description|extracts", "piprop": "original", "pilicense": "any",
        "exintro": "1", "explaintext": "1", "exsentences": "3", "exlimit": "5",
    }) as response:
        data = json.loads(await response.text()) if response.status == 200 else {}
    rows = []
    for page in ((data.get("query") or {}).get("pages") or {}).values():
        about = str(page.get("description") or "")
        kind = "movie" if re.search(r"\bfilm\b", about) else "tv" if re.search(r"series|television|show", about) else None
        year = re.search(r"\b(?:19|20)\d\d\b", about)
        rows.append(_row(re.sub(r"\s*\([^)]*\)$", "", page.get("title") or ""), year and year.group(), kind,
                         ((page.get("original") or {}).get("source") or "").split("?")[0],
                         overview=page.get("extract")))
    return rows


SOURCES = (("imdb", _imdb), ("justwatch", _justwatch), ("tvmaze", _tvmaze),
           ("etvwin", _etvwin), ("wikipedia", _wikipedia))


_FIELDS = ("poster", "year", "overview", "genres")


async def _search(parsed):
    parsed, found, complete = dict(parsed), {}, True
    async with aiohttp.ClientSession(
        headers=_HEADERS, timeout=aiohttp.ClientTimeout(total=SOURCE_TIMEOUT)
    ) as session:
        for name, source in SOURCES:
            try:
                row = choose_row(parsed, await source(session, parsed["title"]))
            except Exception as error:
                logger.info("Details source %s skipped: %s", name, type(error).__name__)
                complete = False
                continue
            if not row:
                continue
            logger.info("Details matched by %s", name)
            for field in _FIELDS:
                if row[field] and not found.get(field):
                    found[field] = row[field]
            if row["rating"] and not found.get("rating"):
                found.update(rating=row["rating"], rating_source=row["rating_source"])
            # The first match's year also binds the sources after it.
            parsed["year"] = parsed["year"] or row["year"]
            if all(found.get(field) for field in _FIELDS):
                break
    return found, complete


async def find_details(parsed) -> dict:
    """poster, year, overview, genres, rating and rating_source as far as the
    sources are certain; possibly empty. Never raises."""
    key = parsed["identity"]
    cached = _cache.get(key)
    if cached and time.time() - cached[0] < _CACHE_TTL:
        return dict(cached[1])
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT):
            found, complete = await _search(parsed)
    except TimeoutError:
        logger.warning("Details lookup timed out")
        return {}
    if not found and not complete:
        return {}  # a source was down: ask again next time
    if len(_cache) >= _CACHE_MAX:
        _cache.clear()
    _cache[key] = (time.time(), found)
    return dict(found)


def fill_missing(metadata, details):
    """TMDB's own values stay; only empty ones are filled."""
    result = dict(metadata)
    for field in _FIELDS:
        result[field] = result.get(field) or details.get(field) or metadata.get(field)
    if not result.get("rating") and details.get("rating"):
        result.update(rating=details["rating"], rating_source=details["rating_source"])
    return result


if __name__ == "__main__":
    import sys

    from plugins.release_identity import parse_release

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(json.dumps(asyncio.run(find_details(parse_release(" ".join(sys.argv[1:])))), indent=1, ensure_ascii=False))
