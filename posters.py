"""Posters for release posts when TMDB has none.

Sources are asked in order and the first certain match wins. "Closest match"
is kept safe: the kind (film or series) and year must agree, numbers in the
title must be the same ("Part 2" never gets Part 1's poster), an undated
series needs the exact title, and two equally good titles give no poster.

Only public pages are read, without any login. Apart from TVMaze and
Wikipedia these are undocumented endpoints: one that changes or refuses is
skipped.

    python posters.py "Some Show S01E01.mkv"     # try the sources by hand
"""

import asyncio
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
_cache: dict[str, tuple[float, str | None]] = {}
_HEADERS = {"User-Agent": "release-poster-lookup/1.0", "Accept": "application/json"}


def _row(title, year, kind, url):
    return {"title": str(title or ""), "year": str(year or "")[:4], "kind": kind, "url": url}


def _score(parsed, row) -> float:
    """0 when the row is not certainly this title, else how close it is."""
    if not row["url"] or row["kind"] != parsed["kind"]:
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


def choose_poster(parsed, rows) -> str | None:
    scored = sorted(((_score(parsed, row), row) for row in rows), key=lambda item: -item[0])
    scored = [item for item in scored if item[0]]
    if not scored:
        return None
    best = {row["url"] for score, row in scored if score == scored[0][0]}
    return best.pop() if len(best) == 1 else None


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
        'content(country:IN,language:"en"){title originalReleaseYear posterUrl}}}}}'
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
                         path and "https://images.justwatch.com" + path))
    return rows


async def _tvmaze(session, title):
    async with session.get("https://api.tvmaze.com/search/shows", params={"q": title}) as response:
        data = json.loads(await response.text()) if response.status == 200 else []
    return [
        _row(show.get("name"), show.get("premiered"), "tv", (show.get("image") or {}).get("original"))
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
        rows.append(_row(item.get("contentName"), "", {"Series": "tv", "Movie": "movie"}.get(item.get("contentType")),
                         images.get("verticalWithTitle") or images.get("horizontalWithTitle")))
    return rows


async def _wikipedia(session, title):
    async with session.get("https://en.wikipedia.org/w/api.php", params={
        "action": "query", "format": "json", "generator": "search", "gsrlimit": "5", "gsrsearch": title,
        "prop": "pageimages|description", "piprop": "original", "pilicense": "any",
    }) as response:
        data = json.loads(await response.text()) if response.status == 200 else {}
    rows = []
    for page in ((data.get("query") or {}).get("pages") or {}).values():
        about = str(page.get("description") or "")
        kind = "movie" if re.search(r"\bfilm\b", about) else "tv" if re.search(r"series|television|show", about) else None
        year = re.search(r"\b(?:19|20)\d\d\b", about)
        rows.append(_row(re.sub(r"\s*\([^)]*\)$", "", page.get("title") or ""), year and year.group(), kind,
                         ((page.get("original") or {}).get("source") or "").split("?")[0]))
    return rows


SOURCES = (("imdb", _imdb), ("justwatch", _justwatch), ("tvmaze", _tvmaze),
           ("etvwin", _etvwin), ("wikipedia", _wikipedia))


async def _search(parsed):
    async with aiohttp.ClientSession(
        headers=_HEADERS, timeout=aiohttp.ClientTimeout(total=SOURCE_TIMEOUT)
    ) as session:
        for name, source in SOURCES:
            try:
                url = choose_poster(parsed, await source(session, parsed["title"]))
            except Exception as error:
                logger.info("Poster source %s skipped: %s", name, type(error).__name__)
                continue
            if url:
                logger.info("Poster found by %s", name)
                return url
    return None


async def find_poster(parsed) -> str | None:
    """A poster URL from the first source that is certain, or None. Never raises."""
    key = parsed["identity"]
    cached = _cache.get(key)
    if cached and time.time() - cached[0] < _CACHE_TTL:
        return cached[1]
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT):
            url = await _search(parsed)
    except TimeoutError:
        return None
    if len(_cache) >= _CACHE_MAX:
        _cache.clear()
    _cache[key] = (time.time(), url)
    return url


if __name__ == "__main__":
    import sys

    from plugins.release_identity import parse_release

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(asyncio.run(find_poster(parse_release(" ".join(sys.argv[1:])))) or "no certain poster")
