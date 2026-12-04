"""Conservative release identity shared by ingestion, review and posters."""

import re
import unicodedata

from database.releases import digest


def title_key(title):
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", title).casefold().replace("_", " ")))


def _match_key(title):
    """title_key with apostrophes closed up: "Dahl's" and "Dahls" are the same."""
    return title_key(re.sub(r"['\u2018\u2019`]", "", str(title or "")))


def release_search_title(title):
    """Drop release tags left behind a title ("Name Extended English 1080p BD Rip")."""
    from plugins.filter import LANGUAGES

    head = re.split(r"\s+\d{3,4}p\b", title, maxsplit=1, flags=re.I)[0]
    if head == title:
        return title
    tags = {"extended", "uncut", "remastered", *(lang.casefold() for lang in LANGUAGES)}
    words = head.split()
    while len(words) > 1 and words[-1].casefold() in tags:
        words.pop()
    return " ".join(words)


def fallback_metadata(parsed):
    """A poster-less post for a title TMDB cannot settle, or None for names too
    vague to announce (no year, and no season with an episode)."""
    if not parsed["year"] and not (parsed["season"] is not None and parsed["episodes"]):
        return None
    return {
        "id": "file-" + parsed["identity"],
        "kind": parsed["kind"],
        "title": parsed["title"],
        "year": parsed["year"],
        # No TMDB season here, so the file-name year stands in as the season year
        # for series; lets a still-airing season still count as a current release.
        "season_year": parsed["year"] if parsed["kind"] == "tv" else "",
        "poster": None,
        "overview": "",
        "genres": [],
        "rating": 0.0,
    }


def parse_release(filename):
    # Reuse the listing parser instead of maintaining another junk-word list.
    from plugins.filter import _display_title, _PROMO_RE, LANGUAGES, QUALITIES

    name = re.sub(r"[._]", " ", _PROMO_RE.sub(" ", filename))
    marker = re.search(
        r"(?<!\w)(?:s(?:eason)?\s*(\d{1,2})(?:\s*e(?:pisode)?\s*(\d{1,3}))?"
        r"|(\d{1,2})x(\d{1,3})|e(?:pisode)?\s*(\d{1,3}))(?!\d)",
        name,
        re.I,
    )
    title, year = _display_title(name[: marker.start()] if marker else filename)
    if marker and not year:
        _, year = _display_title(filename)
    season = int(marker[1] or marker[3]) if marker and (marker[1] or marker[3]) else None
    episode = (
        int(marker[2] or marker[4] or marker[5]) if marker and (marker[2] or marker[4] or marker[5]) else None
    )
    episodes = [episode] if episode is not None else []
    if marker and episode is not None:
        end = re.match(r"\s*-\s*(?:e(?:pisode)?\s*)?(\d{1,3})\b", name[marker.end() :], re.I)
        if end and episode <= int(end[1]) <= episode + 100:
            episodes = list(range(episode, int(end[1]) + 1))
    languages = [
        lang for lang in LANGUAGES if re.search(r"\b" + lang.replace(" ", r"\s+") + r"\b", name, re.I)
    ]
    qualities = [q for q in QUALITIES if re.search(r"\b" + q.replace(" ", r"\s*") + r"\b", name, re.I)]
    qualities = sorted(set("HD Rip" if q == "HDRip" else q for q in qualities))
    kind = "tv" if marker else "movie"
    return {
        "title": title,
        "year": year,
        "kind": kind,
        "season": season,
        "episodes": episodes,
        "languages": languages,
        "qualities": qualities,
        "identity": digest(f"{kind}:{title_key(title)}:{year}:{season}"),
    }


def choose_match(parsed, results, exact_only=False):
    """One certain TMDB row, or None.

    Exact normalized titles first; several are told apart only by the file's
    languages. Otherwise a single longer title that starts with the whole file
    title ("Name" -> "Name - AK47"), for dated films of three words or more.
    For television, a filename year can describe a season rather than the
    premiere, so it cannot select between same-name shows.
    """
    from tmdb import LANGUAGE_CODES

    key = _match_key(parsed["title"])
    dated_film = parsed["kind"] == "movie" and parsed["year"]
    exact, longer = [], []
    for row in results:
        if dated_film and str(row.get("release_date", ""))[:4] != parsed["year"]:
            continue
        names = {
            _match_key(row.get(field)) for field in ("title", "original_title", "name", "original_name")
        }
        if key in names:
            exact.append(row)
        elif not exact_only and dated_film and len(key.split()) >= 3 and any(n.startswith(key + " ") for n in names):
            longer.append(row)
    if len(exact) > 1:
        codes = {LANGUAGE_CODES[lang] for lang in parsed["languages"] if lang in LANGUAGE_CODES}
        exact = [row for row in exact if row.get("original_language") in codes]
        return exact[0] if len(exact) == 1 else None
    matches = exact or longer
    return matches[0] if len(matches) == 1 else None


def spelling_variant(title):
    """Common transliteration variant: "Sathya" and "Satya" are one name."""
    return re.sub(r"(?<=[td])h", "", title, flags=re.I)


def choose_spelling_variant(parsed, results):
    """One row whose name differs only by that spelling. Because the name is
    not exact, the year and the original language must both agree as well."""
    from tmdb import LANGUAGE_CODES

    codes = {LANGUAGE_CODES[lang] for lang in parsed["languages"] if lang in LANGUAGE_CODES}
    if not parsed["year"] or not codes:
        return None
    key = _match_key(spelling_variant(parsed["title"]))
    matches = [
        row for row in results
        if str(row.get("release_date") or row.get("first_air_date") or "")[:4] == parsed["year"]
        and row.get("original_language") in codes
        and key in {_match_key(spelling_variant(str(row.get(field) or "")))
                    for field in ("title", "original_title", "name", "original_name")}
    ]
    return matches[0] if len(matches) == 1 else None


def render_release(post, summary):
    from html import escape

    meta = post["metadata"]
    title = meta["title"][:100]
    if meta.get("year"):
        title += f" ({meta['year']})"
    if post.get("season") is not None:
        title += f" · Season {post['season']}"
    lines = [f"🎬 <b>{escape(title)}</b>"]
    details = list(meta.get("genres", []))[:3]
    if meta.get("rating"):
        details.append(f"{meta.get('rating_source') or 'TMDB'}: {meta['rating']:.1f}/10")
    if details:
        lines.append(escape(" · ".join(details)))
    if meta.get("overview"):
        lines.extend(["", escape(meta["overview"][:240].strip())])
    lines.append("")
    if summary["languages"]:
        lines.append("Languages: " + escape(", ".join(summary["languages"])))
    if summary["qualities"]:
        lines.append("Quality: " + escape(", ".join(summary["qualities"])))
    if summary["episodes"]:
        # Compress only contiguous runs, never imply missing episodes exist.
        runs = []
        start = end = summary["episodes"][0]
        for value in summary["episodes"][1:]:
            if value == end + 1:
                end = value
            else:
                runs.append(str(start) if start == end else f"{start}–{end}")
                start = end = value
        runs.append(str(start) if start == end else f"{start}–{end}")
        rendered = ", ".join(runs)
        if len(rendered) > 100:
            rendered = f"{len(summary['episodes'])} episodes (see files)"
        lines.append("Episodes available: " + rendered)
    lines.append(f"Files available: {summary['count']}")
    return "\n".join(lines)
