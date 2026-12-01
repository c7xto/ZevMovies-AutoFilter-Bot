"""Search-name normalization, tokens, ranking and the search result cache."""

import re
import time
from collections import OrderedDict
from functools import lru_cache
from rapidfuzz import fuzz
from database.duplicate_spool import telegram_file_identity


ANALYTICS_LANGUAGES = (
    "Malayalam",
    "Tamil",
    "Telugu",
    "Hindi",
    "English",
    "Kannada",
    "Dual Audio",
    "Multi Audio",
)


def language_tags_for_name(file_name: str) -> list[str]:
    """Return stable language labels stored at write time for analytics."""
    normalized = " ".join(re.findall(r"[a-z0-9]+", str(file_name).casefold()))
    padded = f" {normalized} "
    return [
        language
        for language in ANALYTICS_LANGUAGES
        if f" {' '.join(re.findall(r'[a-z0-9]+', language.casefold()))} " in padded
    ]


# Search's separator class ([\s.+-_]) doesn't cover brackets, @tags, hashes,
# etc. — a raw filename like "[TamilBlasters.cc]_Balan_(2024)_1080p.mkv"
# can silently fail to match even a correct query because "]" or "(" sits
# where a recognized separator was expected. Normalizing every stored
# file_name to plain space-separated words (same idea as DreamXBotz's
# save_file) removes that whole class of missed matches at the source,
# instead of trying to special-case every possible symbol in the regex.
# A site address ends at its ending (".com", ".co.in"): whatever is glued on is the title.
_JUNK_URL_RE = re.compile(
    r"https?://\S+|www\.[a-z0-9-]+\.[a-z]{2,10}(?:\.(?:in|uk|au))?(?![a-z0-9])", re.IGNORECASE
)
_JUNK_TAG_RE = re.compile(r"@\w+")
_JUNK_SHORT_TAG_RE = re.compile(r"@[A-Za-z0-9]+")
_SYMBOL_RE = re.compile(r"[_\-\.#+$%^&*()!~`,;:\"'?/<>\[\]{}=|\\]")
_WS_COLLAPSE_RE = re.compile(r"\s+")
_SEASON_EPISODE_TOKEN_RE = re.compile(r"s(\d+)e(\d+)")
_SEARCH_EXTENSION_TOKENS = {"mkv", "mp4", "avi", "mov", "zip", "srt"}
_FILE_EXTENSION_WORDS = _SEARCH_EXTENSION_TOKENS | {"webm", "m4v", "ts", "rar", "mp3", "ass", "vtt"}
_OPTIONAL_SEARCH_TOKENS = {
    "malayalam",
    "tamil",
    "telugu",
    "hindi",
    "english",
    "kannada",
    "dual",
    "multi",
    "audio",
    "dubbed",
    "sub",
    "subs",
    "esub",
    "esubs",
    "2160p",
    "1080p",
    "720p",
    "480p",
    "4k",
    "uhd",
    "hdrip",
    "webrip",
    "web",
    "dl",
    "webdl",
    "bluray",
    "predvd",
    "cam",
    "hevc",
    "x265",
    "x264",
    "movie",
    "full",
    "film",
    "series",
    "download",
    "hd",
}
_SEARCH_SERIES_MARKER_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:S(?:EASON)?\s*\d{1,2}|"
    r"E(?:P(?:ISODE)?)?\s*\d{1,3})",
    re.IGNORECASE,
)
_SEARCH_BRACKET_GROUP_RE = re.compile(r"[\[({][^\])}]{1,80}[\])}]")
_STRONG_METADATA_RE = re.compile(
    r"^(?:2160p|1080p|720p|480p|360p|4k|uhd|hdrip|webrip|webdl|"
    r"bluray|predvd|cam|hevc|avc|x26[45]|h26[45]|aac\d*|ddp?\d*|"
    r"eac3|ac3|10bit|amzn|nf|hq|yts|mkv|mp4|avi|mov)$",
    re.IGNORECASE,
)


def normalize_file_name(name: str) -> str:
    """Strip promotional junk (URLs, @mentions) and collapse every
    separator/symbol character to a single space, so every stored
    file_name is consistently space-separated. Falls back to a stripped
    copy of the original if cleaning would otherwise empty it out."""
    if not name:
        return name
    without_urls = _JUNK_URL_RE.sub("", name)
    # "@Channel_Leo_2023.mkv": the tag pattern reaches the extension, because
    # "_" joins the title to it. Then only the "@Channel" part is the tag.
    for tag in (_JUNK_TAG_RE, _JUNK_SHORT_TAG_RE):
        cleaned = _SYMBOL_RE.sub(" ", tag.sub("", without_urls))
        cleaned = _WS_COLLAPSE_RE.sub(" ", cleaned).strip()
        if any(word.casefold() not in _FILE_EXTENSION_WORDS for word in cleaned.split()):
            return cleaned
    return name.strip()


def search_tokens_for_name(name: str, *, stored: bool = False) -> list[str]:
    """Create a bounded, stable token array suitable for a multikey index.

    ``stored=True`` (save/backfill only) also adds the split "sNN"/"eNN"
    tokens for "SxxEyy"; queries never use them since old rows lack them.
    """
    tokens = [token[:64] for token in normalize_file_name(name).casefold().split() if token]
    result = list(dict.fromkeys(tokens))[:32]
    if stored:
        for token in list(result):
            episode = _SEASON_EPISODE_TOKEN_RE.fullmatch(token)
            if episode:
                result += [f"s{episode.group(1)}", f"e{episode.group(2)}"]
        result = list(dict.fromkeys(result))[:40]
    return result


@lru_cache(maxsize=16384)
def normalized_search_identity(name: str) -> str:
    """Stable, compact identity used for ranking and duplicate suppression.

    It is derived from the existing normalized filename, so legacy records
    need no migration and no second large indexed field is stored in Atlas.
    """
    tokens = normalize_file_name(name).casefold().split()
    while tokens and tokens[-1] in _SEARCH_EXTENSION_TOKENS:
        tokens.pop()
    return " ".join(tokens)


def deduplicate_search_results(files: list) -> list:
    """Remove identical file IDs and identical name/size records stably."""
    unique = []
    seen_file_ids = set()
    seen_content = set()
    for file_doc in files:
        file_id = file_doc.get("file_id")
        identity = normalized_search_identity(file_doc.get("file_name", ""))
        signature = (identity, int(file_doc.get("file_size", 0) or 0))
        if file_id and file_id in seen_file_ids:
            continue
        if identity and signature in seen_content:
            continue
        if file_id:
            seen_file_ids.add(file_id)
        if identity:
            seen_content.add(signature)
        unique.append(file_doc)
    return unique


def _is_optional_search_token(token: str) -> bool:
    return bool(re.fullmatch(r"(?:19|20)\d{2}", token)) or (token.casefold() in _OPTIONAL_SEARCH_TOKENS)


def primary_search_identity(name: str) -> str:
    """Extract the title users see, excluding hidden episode-title text."""
    without_tags = _SEARCH_BRACKET_GROUP_RE.sub(" ", name or "")
    normalized = normalize_file_name(without_tags)
    tokens = normalized.split()
    while tokens and tokens[-1].casefold() in _SEARCH_EXTENSION_TOKENS:
        tokens.pop()
    if not tokens:
        return ""

    normalized = " ".join(tokens)
    series_marker = _SEARCH_SERIES_MARKER_RE.search(normalized)
    if series_marker:
        return normalized[: series_marker.start()].strip().casefold()

    year_positions = [index for index, token in enumerate(tokens) if re.fullmatch(r"(?:19|20)\d{2}", token)]
    if year_positions:
        # For numeric titles such as ``1917 2019``, the final year is release
        # metadata while the earlier number remains part of the title.
        cut_at = year_positions[-1]
        title_tokens = tokens[:cut_at]
        if title_tokens:
            return " ".join(title_tokens).casefold()

    for index, token in enumerate(tokens[1:], 1):
        if _STRONG_METADATA_RE.fullmatch(token):
            return " ".join(tokens[:index]).casefold()
    return " ".join(tokens).casefold()


def _fuzzy_query_identity(query: str) -> str:
    identity = normalized_search_identity(query)
    marker = _SEARCH_SERIES_MARKER_RE.search(identity)
    # The file's identity ends before "S01E02" too; a short title must not be
    # measured against a query that still carries it.
    if marker and identity[: marker.start()].strip():
        identity = identity[: marker.start()]
    tokens = identity.split()
    title_tokens = [token for token in tokens if not _is_optional_search_token(token)]
    return " ".join(title_tokens or tokens)


def rank_search_results(query: str, files: list, max_results: int) -> list:
    """Keep candidates whose visible title fuzzily matches the query.

    Scoring a bounded Mongo result set makes typo tolerance inexpensive while
    ensuring a phrase found only in an episode title cannot outrank a movie
    with that actual title.
    """
    query_identity = _fuzzy_query_identity(query)
    if not query_identity or not files:
        return []

    scored = []
    for position, file_doc in enumerate(files):
        identity = primary_search_identity(file_doc.get("file_name", ""))
        if not identity:
            continue
        direct_score = fuzz.ratio(query_identity, identity)
        weighted_score = fuzz.WRatio(query_identity, identity)
        score = (0.7 * direct_score) + (0.3 * weighted_score)
        if identity == query_identity:
            score = 100.0
        elif identity.startswith(query_identity + " "):
            score = max(score, 96.0)
        elif len(query_identity.split()) == len(identity.split()):
            # A user may reverse two title words. Apply the order-independent
            # score only when neither side contains extra words.
            score = max(
                score,
                fuzz.token_sort_ratio(query_identity, identity) * 0.9,
            )
        scored.append((score, position, {**file_doc, "_relevance": round(score, 1)}))

    if not scored:
        return []
    best_score = max(item[0] for item in scored)
    if best_score < 75.0:
        return []
    cutoff = max(75.0, best_score - 10.0)
    ranked = sorted(
        (item for item in scored if item[0] >= cutoff),
        key=lambda item: (-item[0], item[1]),
    )
    return [item[2] for item in ranked[:max_results]]


def _catalog_identities(file_names: list[str]) -> list[str]:
    return [primary_search_identity(name) for name in file_names]


def deduplicate_file_batch(files_list):
    """Keep the first Telegram/content identity and count rejected rows."""
    unique_files = []
    seen_file_ids = set()
    seen_unique_ids = set()
    seen_telegram_ids = set()
    duplicate_count = 0
    for file_doc in files_list:
        fid = file_doc.get("file_id")
        unique_id = file_doc.get("file_unique_id") or ""
        telegram_identity = telegram_file_identity(fid)
        if (
            not fid
            or fid in seen_file_ids
            or (unique_id and unique_id in seen_unique_ids)
            or (telegram_identity and telegram_identity in seen_telegram_ids)
        ):
            duplicate_count += 1
            continue
        seen_file_ids.add(fid)
        if unique_id:
            seen_unique_ids.add(unique_id)
        if telegram_identity:
            seen_telegram_ids.add(telegram_identity)
        unique_files.append(file_doc)
    return unique_files, duplicate_count


class _SearchCache:
    """In-process, memory-bounded TTL cache for short-lived search-pagination
    sessions. Replaces the old MongoDB-backed search_cache collection —
    sessions auto-expire within minutes and don't need to survive a restart
    or be shared across processes (the bot already enforces single-instance
    execution via a flock lock), so externalizing them to Mongo only cost a
    network round-trip on every pagination click and file-send tap."""

    def __init__(self, maxsize=2000, default_ttl=600):
        self.maxsize = maxsize
        self.default_ttl = default_ttl
        self._data = OrderedDict()  # session_id -> (inserted_at, payload)
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    def set(self, session_id, payload):
        self._data.pop(session_id, None)
        if len(self._data) >= self.maxsize:
            self._data.popitem(last=False)  # evict least-recently-inserted
            self.evictions += 1
        self._data[session_id] = (time.time(), payload)

    def get(self, session_id):
        entry = self._data.get(session_id)
        if not entry:
            self.misses += 1
            return None
        inserted_at, payload = entry
        if time.time() - inserted_at > self.default_ttl:
            del self._data[session_id]
            self.misses += 1
            return None
        self.hits += 1
        return payload

    def purge(self, older_than_seconds):
        cutoff = time.time() - older_than_seconds
        expired = [k for k, (inserted_at, _) in self._data.items() if inserted_at < cutoff]
        for k in expired:
            del self._data[k]

    def clear(self):
        self._data.clear()

    def snapshot(self):
        return {
            "size": len(self._data),
            "maxsize": self.maxsize,
            "hits": self.hits,
            "misses": self.misses,
            "evictions": self.evictions,
        }
