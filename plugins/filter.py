import os
import re
from functools import lru_cache
import time
import secrets
import asyncio
import logging
from collections import Counter
from urllib.parse import quote
from dotenv import load_dotenv
from pyrogram.errors import (
    MessageNotModified,
    FileIdInvalid,
    FileReferenceEmpty,
    FileReferenceExpired,
    FileReferenceInvalid,
    MediaEmpty,
    MediaInvalid,
)
from pyrogram import Client, filters
from pyrogram.enums import ButtonStyle, ChatType, ParseMode
from pyrogram.types import Message, InlineKeyboardButton, InlineKeyboardMarkup, CallbackQuery
from pyrogram.types import InlineKeyboardMarkup as _RawKeyboardMarkup
from plugins.mobile_ui import (
    MobileInlineKeyboardMarkup as InlineKeyboardMarkup,
    display_width,
)
from database.db import db, primary_search_identity
from database.file_bot import is_stale_file
from database.local_state import local_state
from plugins.access_policy import enforce_user_action
from plugins.callbacks import answer_callback_safely
from plugins.req_fsub import check_verification_gates
from plugins.search_indicator import show_search_indicator, remove_search_indicator
from plugins.workload import (
    WorkloadRejected,
    delivery_guard,
    enforce_search_rate_limits,
    interactive_slot,
    interactive_callback,
    search_slot,
    validate_search_query,
)
from plugins.telegram_retry import DELIVERY_RETRY, INTERACTIVE_RETRY, telegram_call
from plugins.task_supervisor import TaskConflict, supervisor
from plugins import ui_text
from plugins.title_prefix import strip_title_prefix
import tmdb
from utils import (
    _no_preview,
    _html,
    callback_data,
    html_user_mention,
)

load_dotenv()
logger = logging.getLogger(__name__)

IGNORE_WORDS = {"hi", "hello", "bro", "pls", "plz", "bot", "help", "admin", "sir"}

LANGUAGES = ["Malayalam", "Tamil", "Telugu", "Hindi", "English", "Kannada", "Dual Audio", "Multi Audio"]
QUALITIES = ["4K", "1080p", "720p", "480p", "HDRip", "WEB-DL", "WEBRip", "BluRay", "PreDVD", "CAM", "HD Rip"]

LANG_EMOJI = {
    "Malayalam": "🌴",
    "Tamil": "🎭",
    "Telugu": "⭐",
    "Hindi": "🇮🇳",
    "English": "🌍",
    "Kannada": "🏵",
    "Dual Audio": "🎧",
    "Multi Audio": "🎵",
    "Other": "🌐",
}


async def send_smart_log(client, text, reply_markup=None, parse_mode=None):
    try:
        config = await db.get_config()
        log_chat = config.get("log_channel", 0)
        if log_chat:
            options = _no_preview()
            if parse_mode is not None:
                options["parse_mode"] = parse_mode
            await client.send_message(
                log_chat,
                text,
                reply_markup=reply_markup,
                **options,
            )
        else:
            logger.warning("Log message not sent: no log channel is set")
    except Exception as error:
        logger.warning("Log message not sent: %s", type(error).__name__)


# Filler is only stripped as a leading run that contains a clear request word
# ("pls send me the movie leo"), so titles such as "Me Before You" or
# "Need for Speed" keep every word.
_REQUEST_WORDS = {"please", "pls", "plz", "send", "download", "provide"}
# Weak words ("bro daddy", "hd hub") are filler only beside a real request word.
_FILLER_WORDS = _REQUEST_WORDS | {
    "bro", "link", "hd", "print", "me", "you", "i", "can", "need", "want", "movie", "series", "the",
}
_WS_RE = re.compile(r"\s+")


def clean_query(query):
    # Treat filename-style separators as spaces. Users often paste indexed
    # names such as ``aavesham_2024-malayalam``; those should search exactly
    # like normal words, without carrying visual noise into result headings.
    q = re.sub(r"[_.\-–—]+", " ", query.lower())
    words = _WS_RE.sub(" ", q).strip().split()
    lead = 0
    while lead < len(words) and words[lead] in _FILLER_WORDS:
        lead += 1
    if _REQUEST_WORDS.intersection(words[:lead]) and lead < len(words):
        words = words[lead:]
    return " ".join(words)


def _attribute_regex(value: str):
    parts = [re.escape(part) for part in re.split(r"[\s._\-–—]+", value) if part]
    return re.compile(r"\b" + r"\s*".join(parts) + r"\b", re.IGNORECASE)


_LANG_RES = [(language, _attribute_regex(language)) for language in LANGUAGES]
_QUAL_RES = [(quality, _attribute_regex(quality)) for quality in QUALITIES]


@lru_cache(maxsize=8192)  # every tap on a result list reads up to 300 names again
def extract_attributes(filename):
    normalized = re.sub(r"[._\-–—]+", " ", filename)
    lang = next((l for l, pat in _LANG_RES if pat.search(normalized)), "Other")
    if lang == "Other":
        if re.search(r"\bmulti(?:\s*audio)?\b", normalized, re.IGNORECASE):
            lang = "Multi Audio"
        elif re.search(r"\bdual(?:\s*audio)?\b", normalized, re.IGNORECASE):
            lang = "Dual Audio"
    qual = next((q for q, pat in _QUAL_RES if pat.search(normalized)), "Other")
    if qual.lower() == "hdrip":
        qual = "HD Rip"
    return lang, qual


def _extract_codec(filename: str) -> str:
    normalized = re.sub(r"[._\-–—]+", " ", filename)
    if re.search(r"\b(?:hevc|x265|h\s*265)\b", normalized, re.IGNORECASE):
        return "HEVC"
    if re.search(r"\b(?:avc|x264|h\s*264)\b", normalized, re.IGNORECASE):
        return "H.264"
    if re.search(r"\bav1\b", normalized, re.IGNORECASE):
        return "AV1"
    return ""


# ── Display-only title cleanup ───────────────────────────────────────────────
# Never touches the stored file_name — purely how a filename is *rendered*
# in a button label or delivered-file caption.
_EXT_RE = re.compile(r"(?:\.|\b)(mkv|mp4|avi|mov|zip|srt)\s*$", re.IGNORECASE)
_YEAR_RE = re.compile(r"^(19\d{2}|20\d{2})$")
_PAREN_YEAR_RE = re.compile(r"[\(\[](\d{4})[\)\]]")
_BRACKET_GROUP_RE = re.compile(r"[\[\(].*?[\]\)]")
_TITLE_SEP_RE = re.compile(r"[._\-–—]+")
_LISTING_SEP_RE = re.compile(r"[._\-–—#+|]+")
_TITLE_WS_RE = re.compile(r"\s+")
_STRAY_BRACKET_RE = re.compile(r"[\[\]\(\)\{\}]+")
_PROMO_RE = re.compile(
    r"(?:https?://\S+|www\.\S+|(?:t|telegram)\.me/\S+|@[A-Za-z0-9_]+)",
    re.IGNORECASE,
)

# Codec/subtitle/release-group tags that aren't in LANGUAGES/QUALITIES but
# still need to be recognized as "metadata, not title" when walking backward
# through a filename's tokens (see _display_title below).
_JUNK_WORDS = {
    "x264",
    "x265",
    "h264",
    "h265",
    "hevc",
    "avc",
    "aac",
    "aac2",
    "ac3",
    "eac3",
    "ddp",
    "ddp5",
    "dd5",
    "esub",
    "esubs",
    "hsub",
    "hsubs",
    "10bit",
    "hdcam",
    "tsrip",
    "dvdrip",
    "hq",
    "nf",
    "amzn",
    "brrip",
    "bdrip",
    "webrip",
    "webdl",
    "bluray",
    "proper",
    "repack",
    "telly",
    "zee5",
    "sonyliv",
    "jiohotstar",
    "sunxt",
    "voot",
    "manoramamax",
    "collective",
    "etrg",
    "yts",
    "true",
    "vbr",
    "bigil",
    "ddh",
    "dd",
    "mkv",
    "mp4",
    "avi",
    "mov",
    "zip",
    "srt",
}


def _metadata_key(value: str) -> str:
    return re.sub(r"[\s._\-–—]+", " ", value.lower()).strip()


_QUALITY_LOWER = {_metadata_key(q) for q in QUALITIES}
_LANGUAGE_LOWER = {_metadata_key(l) for l in LANGUAGES}
_TITLE_LANGUAGE_WORDS = {
    "tamil", "malayalam", "telugu", "kannada", "hindi", "tam", "mal", "tel", "kan", "hin",
}
_TECH_TOKEN_RE = re.compile(
    r"^(?:2160p|1080p|720p|480p|360p|\d+(?:\.\d+)?(?:mb|gb)|"
    r"\d{3,4}k(?:bps)?|\d(?:\.\d)?ch|"
    r"dd\+?\d*|ddp?\d(?:\.\d)?|aac\d?|ac3|eac3|h26[45]|x26[45]|hevc|avc|10bit)$",
    re.IGNORECASE,
)


def _is_year_token(tok: str) -> bool:
    return bool(_YEAR_RE.match(tok))


def _is_metadata_word(tok: str) -> bool:
    """Quality/language/codec-junk classification — deliberately excludes
    year tokens, which _display_title handles separately (a filename can
    legitimately contain two 4-digit-looking tokens — a numeric title like
    "1917"/"2012" AND its real release year — and only one of them should
    ever be consumed as metadata)."""
    low = _metadata_key(tok)
    if low in _QUALITY_LOWER or low in _LANGUAGE_LOWER or low in _JUNK_WORDS:
        return True
    return bool(_TECH_TOKEN_RE.fullmatch(low))


@lru_cache(maxsize=8192)
def _display_title(filename: str) -> tuple:
    """Derives a clean display title + year from a raw indexed filename, for
    presentation only (button labels / delivered-file captions) — never
    touches the stored file_name.

    An unwrapped release year is treated as the strongest movie-title
    boundary. This is important for real release names whose suffix ends in
    an unknown uploader tag: one unfamiliar word must not make the whole
    ``1080p WEB-DL ...`` tail leak back into the visible title. Filenames
    without that boundary still use the conservative backward metadata
    walk. Season/episode markers (S01E01 etc.) remain part of series titles.
    """
    # Promotional handles and URLs are never useful to a user choosing a
    # file. Remove them before the extension so ``movie.mkv @channel`` also
    # loses its extension correctly.
    name = _PROMO_RE.sub(" ", filename).strip()
    name = _EXT_RE.sub("", name)

    # A parenthesized/bracketed 4-digit year is unambiguous regardless of
    # what the rest of the title looks like (a numeric title like "300" or
    # "2012" is never itself wrapped in its own parens).
    paren_match = _PAREN_YEAR_RE.search(name)
    paren_year = paren_match.group(1) if paren_match else None
    # Uploader/channel junk in front of the title ("MM", "NewRelease",
    # "Hotstar Tamil", "[Channel]") is not part of it.
    name = strip_title_prefix(name, _is_metadata_word)
    # Keep a bracketed year as a bare year, so it still ends the title:
    # "Salaam e Ishq (2006) HQ HDRip ... Tamil + H" must not keep that tail.
    name = _PAREN_YEAR_RE.sub(lambda match: f" {match.group(1)} ", name)

    # Strip every complete bracket group (site tags like [TamilMV], the
    # year annotation just captured above, etc.) — replace with a space,
    # not empty, so two words butting up against a bracket don't fuse.
    name = _BRACKET_GROUP_RE.sub(" ", name)
    name = _STRAY_BRACKET_RE.sub(" ", name)
    # Normalize remaining separators to spaces before tokenizing —
    # underscore is a \w character, so naive \b-based regex matching would
    # silently fail against underscore-separated filenames otherwise.
    norm = _TITLE_SEP_RE.sub(" ", name)
    tokens = [t for t in _TITLE_WS_RE.split(norm) if t]

    year_positions = [index for index, token in enumerate(tokens) if _is_year_token(token)]
    release_year_index = None
    numeric_title_only = False
    if year_positions:
        if len(year_positions) > 1:
            release_year_index = year_positions[-1]
        elif year_positions[0] > 0:
            release_year_index = year_positions[0]
        else:
            # ``1917 1080p`` is a numeric title with no separate release
            # year. Keep 1917 as the title while still discarding its tail.
            numeric_title_only = True

    i = release_year_index if release_year_index is not None else len(tokens)
    year_consumed = release_year_index is not None
    metadata_consumed = release_year_index is not None or numeric_title_only
    if numeric_title_only:
        i = 1
    if release_year_index is not None:
        # "Leo Tamil 2023", "Leo Tam 2023": a release language right before
        # the year is not part of the title. English is left alone ("Johnny English").
        while i > 1 and tokens[i - 1].lower() in _TITLE_LANGUAGE_WORDS:
            i -= 1

    while release_year_index is None and not numeric_title_only and i > 0:
        if i >= 2:
            phrase = _metadata_key(f"{tokens[i - 2]} {tokens[i - 1]}")
            if phrase in _QUALITY_LOWER or phrase in _LANGUAGE_LOWER:
                i -= 2
                metadata_consumed = True
                continue
            if re.fullmatch(r"h 26[45]", phrase):
                i -= 2
                metadata_consumed = True
                continue
            # Audio layouts are frequently written as ``DDP5.1`` and become
            # two tokens after separator cleanup. Consume the pair together
            # so the trailing ``1`` never leaks into the movie title.
            if re.fullmatch(r"(?:ddp?|aac)\d+ \d+", phrase):
                i -= 2
                metadata_consumed = True
                continue
        tok = tokens[i - 1]
        if _is_year_token(tok):
            if year_consumed:
                break  # a 2nd year-shaped token further back is the title, not metadata
            year_consumed = True
            i -= 1
            metadata_consumed = True
            continue
        if _is_metadata_word(tok):
            i -= 1
            metadata_consumed = True
            continue
        # Some indexes repeat a short title acronym immediately before the
        # language metadata (for example ``K G F Chapter 1 2018 KGF Tamil``).
        # Remove only an all-uppercase duplicate after genuine metadata was
        # already consumed, keeping normal title words untouched.
        compact = re.sub(r"[^A-Za-z0-9]", "", tok)
        previous_tokens = tokens[: i - 1]
        joined_head = "".join(previous_tokens[:4]).lower()
        if (
            metadata_consumed
            and 2 <= len(compact) <= 8
            and compact.isupper()
            and (
                compact.lower() in {p.lower() for p in previous_tokens}
                or joined_head.startswith(compact.lower())
            )
        ):
            i -= 1
            continue
        break

    title = " ".join(tokens[:i]).strip(" |")
    title = re.sub(
        r"\b(?:[A-Z]\s+){1,}[A-Z]\b",
        lambda match: match.group(0).replace(" ", ""),
        title,
    )
    tail_tokens = tokens[i:]

    if not title:
        title = " ".join(tokens)  # nothing recognized — no safe cut point

    if paren_year:
        year = paren_year
    else:
        year = next((t for t in tail_tokens if _is_year_token(t)), "")
        if numeric_title_only:
            year = ""

    clean_fallback = _TITLE_WS_RE.sub(" ", _TITLE_SEP_RE.sub(" ", name)).strip(" |")
    return (title or clean_fallback or filename.strip(), year)


async def _auto_delete_search(status_msg, original_msg, manual_query):
    await db.schedule_deletion(status_msg.chat.id, status_msg.id, 300)
    if not manual_query:
        await db.schedule_deletion(original_msg.chat.id, original_msg.id, 300)


async def _auto_delete_file(
    sent_msg, file_name, bot_username, delete_seconds=300, warning_msg=None, file_obj_id=None
):
    """Schedule a durable deletion of the file (and its warning).

    With ``file_obj_id`` the deletion worker then turns the warning into the
    "file deleted" message with a GET FILE deep link (edited in place; a new
    message only when that edit fails), so the warning is not deleted. The
    job, warning id included, survives restarts.
    """
    followup = None
    if file_obj_id:
        followup = {"kind": "get_file", "file_ref": str(file_obj_id)}
        if warning_msg is not None:
            followup["edit_message_id"] = int(warning_msg.id)
    await db.schedule_deletion(
        sent_msg.chat.id,
        sent_msg.id,
        delete_seconds,
        extra_message_ids=[warning_msg.id] if warning_msg is not None and not file_obj_id else None,
        followup=followup,
    )


def _fmt_size(file_doc):
    size_mb = file_doc.get("file_size", 0) / (1024 * 1024)
    if size_mb >= 1000:
        return f"{size_mb / 1024:.2f} GB"
    return f"{size_mb:.2f} MB"


_EPISODE_TAG_RE = re.compile(
    r"(?<![A-Za-z0-9])S\s*(\d{1,2})\s*E\s*(\d{1,3})(?![A-Za-z0-9])",
    re.IGNORECASE,
)


@lru_cache(maxsize=8192)
def _series_identity(filename: str) -> tuple[str, str]:
    """Extract only the series name and SxxExx marker.

    Text between the episode marker and technical metadata is normally the
    episode title. Excluding it prevents labels such as ``Reacher Welcome to
    Margrave`` from looking like two unrelated titles.
    """
    marker = _SERIES_RE.search(filename)
    prefix = filename[: marker.start()] if marker else filename
    title, year = _display_title(prefix)
    if not year:
        # Release years are commonly placed after SxxExx.  Keep that year in
        # the compact series identity without bringing the episode title back.
        _, year = _display_title(filename)
    if not title:
        title = "Series"
    identity = f"{title} ({year})" if year else title

    season_match = _SEASON_NUM_RE.search(filename)
    episode_match = _EPISODE_NUM_RE.search(filename)
    season = int(season_match.group(1)) if season_match else (1 if episode_match else 0)
    episode = int(episode_match.group(1)) if episode_match else 0
    if episode:
        marker_text = f"S{season:02d}E{episode:02d}"
    elif season:
        marker_text = f"S{season:02d}"
    else:
        marker_text = "EP"
    return identity, marker_text


def _flat_file_label(file_doc: dict, max_length: int | None = None) -> str:
    """Build a compact, structured label without release-name clutter.

    Movies show size, verified-looking title identity and language. Series add
    the season/episode marker. Quality, codec, source and release-group tokens
    stay out of the button because they are the main cause of mobile overflow.
    """
    filename = file_doc.get("file_name", "")
    fields = [f"[{_fmt_size(file_doc)}]"]
    if _is_series(filename):
        identity, episode = _series_identity(filename)
        fields.append(f"[{episode}]")
    else:
        title, year = _display_title(filename)
        identity = f"{title} ({year})" if year else title
    fields.append(identity or "Unnamed file")

    language, _ = extract_attributes(filename)
    if language not in ("", "Other"):
        fields.append(f"• {language}")

    label = " ".join(fields)
    if max_length is not None and len(label) > max_length:
        return label[: max(1, max_length - 1)].rstrip() + "…"
    return label


# Whole label (size + name) fits one phone-width button without Telegram's
# own mid-word ellipsis.
RESULT_BUTTON_MAX_WIDTH = 60
_RAW_NAME_SEP_RE = re.compile(r"[._]+")


def _button_size(file_doc: dict) -> str:
    """Reference-style size: B/KB/MB/GB with two decimals, e.g. ``1.08 GB``."""
    value = float(max(0, int(file_doc.get("file_size", 0) or 0)))
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{value:.2f} GB"


def _truncate_display_text(value: str, max_width: int) -> str:
    """Truncate by rendered character width rather than Python length."""
    value = str(value or "").strip()
    if display_width(value) <= max_width:
        return value
    if max_width <= 1:
        return "…" if max_width == 1 else ""

    kept = []
    used = 0
    target = max_width - 1
    for character in value:
        character_width = display_width(character)
        if used + character_width > target:
            break
        kept.append(character)
        used += character_width
    return "".join(kept).rstrip(" ([") + "…"


_VIDEO_EXT_TAIL_RE = re.compile(r"\s+(?:mkv|mp4|avi|webm|m4v|mov|ts)$", re.IGNORECASE)


_JUNK_TLDS = r"(?:com|net|org|in|co|me|info|xyz|club|tv|cc|to|ws|lol|site|top|vip|cam|life|live|cyou|pro|biz|ink|rest|fun|one)"
_JUNK_SITES = (
    r"tamil(?:blasters|mv|rockers|yogi)|1tamilmv|isaimini|movierulz|filmyzilla|filmywap|mkvcinemas|"
    r"hdhub4u|vegamovies|bolly4u|katmoviehd|skymovieshd|worldfree4u|teamtamil|moviesda|jiorockers"
)
_JUNK_RE = re.compile(
    r"@\s?TG[\s_]*UPDATES\d*"  # "@TG UPDATES1" / "@TG_UPDATES"
    r"|@\w+"  # uploader tags
    r"|\bwww[.\s][\w-]+[.\s]" + _JUNK_TLDS + r"\b"  # website tags
    r"|\[[^\]]*(?:" + _JUNK_SITES + r"|\." + _JUNK_TLDS + r"\b|@)[^\]]*\]",  # [TamilBlasters]
    re.IGNORECASE,
)
_JUNK_SEP_RUN_RE = re.compile(r"(\s[-|])(?:\s*[-|])+")


def _clean_file_name(name: str) -> str:
    """Strip uploader/website tags and the separators they leave behind."""
    name = _JUNK_RE.sub(" ", str(name or ""))
    name = _JUNK_SEP_RUN_RE.sub(r"\1", name)
    name = _TITLE_WS_RE.sub(" ", name).strip()
    return name.strip(" |-")


def _file_button_label(file_doc: dict, max_width: int = RESULT_BUTTON_MAX_WIDTH) -> str:
    """``[1.39 GB] <cleaned file name>``, trimmed to ``max_width`` with "…".

    Uploader/site tags and the extension are removed; dots/underscores become
    spaces. Plain text only: fancy fonts never go on file buttons."""
    raw_name = _RAW_NAME_SEP_RE.sub(" ", _clean_file_name(file_doc.get("file_name", "")))
    raw_name = _TITLE_WS_RE.sub(" ", raw_name).strip()
    raw_name = _VIDEO_EXT_TAIL_RE.sub("", raw_name) or "Unnamed file"
    return _truncate_display_text(f"[{_button_size(file_doc)}] {raw_name}", max_width)


def _build_results_caption(
    query: str, total: int, page: int, total_pages: int, first_name: str = "", more: bool = False
) -> str:
    """Build the identical results heading used in DMs and groups (0-based page).

    Sessions keep at most MAX_SESSION_RESULTS files, so a larger total says
    how many of them can be paged through."""
    shown = MAX_SESSION_RESULTS if total > MAX_SESSION_RESULTS else None
    return ui_text.results_caption(query, first_name, total, page + 1, total_pages, more=more, shown=shown)


_SERIES_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:S(?:EASON)?[\s._-]*\d{1,2}"
    r"(?:(?=E(?:P(?:ISODE)?)?[\s._-]*\d)|(?![A-Za-z0-9]))|"
    r"E(?:P(?:ISODE)?)?[\s._-]*\d{1,3}|"
    r"\d{1,2}x0*\d{2,3}(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
# The guard keeps tags such as "[S4U]" from reading as season 4.
_SEASON_NUM_RE = re.compile(
    r"(?<![A-Za-z0-9])S(?:EASON)?[\s._-]*0*(\d{1,2})(?:(?=E(?:P(?:ISODE)?)?[\s._-]*\d)|(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
_SXE_RE = re.compile(r"(?<![A-Za-z0-9])(\d{1,2})x0*(\d{2,3})(?![A-Za-z0-9])", re.IGNORECASE)
_EPISODE_NUM_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:S(?:EASON)?[\s._-]*\d{1,2}[\s._-]*)?"
    r"E(?:P(?:ISODE)?)?[\s._-]*0*(\d{1,3})",
    re.IGNORECASE,
)


def _is_series(filename: str) -> bool:
    return bool(_SERIES_RE.search(filename))


def _has_series_content(results: list) -> bool:
    return any(_is_series(f.get("file_name", "")) for f in results)


def _series_sort_key(f):
    name = f.get("file_name", "")
    s = _SEASON_NUM_RE.search(name)
    e = _EPISODE_NUM_RE.search(name)
    season = int(s.group(1)) if s else (1 if e else 0)
    episode = int(e.group(1)) if e else 0
    x = None if (s or e) else _SXE_RE.search(name)
    if x:
        season, episode = int(x.group(1)), int(x.group(2))
    size = int(f.get("file_size", 0) or 0)
    # Episode/year tokens must not split one show into several sort groups.
    show_tokens = primary_search_identity(name).split()
    show = " ".join(
        show_tokens[:1]
        + [t for t in show_tokens[1:] if not re.fullmatch(r"(?:19|20)\d{2}|\d{1,2}x\d{2,3}|s\d+e\d+", t)]
    )
    if s or e or x:
        return (0, show, season, episode, size, name.casefold())
    return (1, "", 0, 0, -size, name.casefold())


def _title_words(text: str) -> list:
    return [w for w in re.findall(r"[a-z0-9]+", str(text).casefold()) if not re.fullmatch(r"(?:19|20)\d{2}", w)]


def _exact_title_first(results: list, query: str | None) -> list:
    """Without a season/episode token in the query, non-series files whose
    clean title equals the query lead (e.g. "avatar": the film before the
    Airbender episodes); everything else keeps its order."""
    if not query or _SERIES_RE.search(query) or _SEASON_NUM_RE.search(query):
        return results
    wanted = _title_words(query)
    if not wanted:
        return results
    exact, rest = [], []
    for file_doc in results:
        name = file_doc.get("file_name", "")
        is_exact = not _is_series(name) and _title_words(_display_title(name)[0]) == wanted
        (exact if is_exact else rest).append(file_doc)
    return exact + rest


_SUBTITLE_RE = re.compile(r"(?:^|[\s._-])(?:srt|ass|sub|vtt)$", re.IGNORECASE)


_SUBTITLE_WORD_RE = re.compile(r"(?:^|[\s._\-\[(])(?:subs?|subtitles?|esubs?)(?:$|[\s._\-\])])")
_ARCHIVE_TAIL_RE = re.compile(r"(?:^|[\s._-])(?:zip|rar|7z)$")


def _is_subtitle(file_doc: dict) -> bool:
    name = str(file_doc.get("file_name", "") or "").strip()
    if _SUBTITLE_RE.search(name):
        return True
    small = int(file_doc.get("file_size", 0) or 0) < 5 * 1024 * 1024
    lowered = name.lower()
    if small and (lowered.endswith("srt") or _SUBTITLE_WORD_RE.search(lowered)):
        return True
    # A small archive next to episodes is a subtitle pack, not a video.
    return small and _ARCHIVE_TAIL_RE.search(lowered) is not None


def _subtitles_last(results: list) -> list:
    """Stable partition: video files first, subtitle files after them."""
    return [f for f in results if not _is_subtitle(f)] + [f for f in results if _is_subtitle(f)]


def _sort_results(results: list, seen_labels: set | None = None, query: str | None = None) -> list:
    """Movies sort large-to-small; series sort by season and episode.

    A mixed search keeps episodic matches first in chronological order and
    puts any related movie/non-series matches afterwards by descending size,
    except that exact-title movies lead when ``query`` names no season.
    ``seen_labels`` lets a later tier skip duplicates of an earlier one.
    """
    if not results:
        return []
    unique_results = []
    seen_labels = set() if seen_labels is None else seen_labels
    for file_doc in results:
        # Use the untruncated smart label plus exact byte size as the semantic
        # identity. This catches duplicate releases with different Telegram
        # file IDs or harmless source-prefix differences while retaining real
        # variants (different episode, size, language, quality or codec).
        signature = (
            int(file_doc.get("file_size", 0) or 0),
            _flat_file_label(file_doc, max_length=512).casefold(),
        )
        if signature in seen_labels:
            continue
        seen_labels.add(signature)
        unique_results.append(file_doc)

    if _has_series_content(unique_results):
        return _subtitles_last(_exact_title_first(sorted(unique_results, key=_series_sort_key), query))
    return _subtitles_last(
        sorted(
            unique_results,
            key=lambda f: (
                -(f.get("_relevance") or 0),
                -int(f.get("file_size", 0) or 0),
                f.get("file_name", "").casefold(),
            ),
        )
    )


def _build_caption(config, file_data, delete_minutes, bot_username):
    raw_filename = file_data.get("file_name", "")
    if _is_series(raw_filename):
        identity, episode = _series_identity(raw_filename)
        clean_filename = f"{identity} • {episode}"
    else:
        title, year = _display_title(raw_filename)
        clean_filename = f"{title} ({year})" if year else title
    template = config.get("file_caption_template", "")
    if template:
        f_lang, f_qual = extract_attributes(raw_filename)
        codec = _extract_codec(raw_filename)
        size_mb = file_data.get("file_size", 0) / (1024 * 1024)
        size_str = f"{size_mb / 1024:.2f}GB" if size_mb > 1024 else f"{size_mb:.0f}MB"
        try:
            return template.format(
                filename=_html(clean_filename),
                raw_filename=_html(raw_filename),
                size=size_str,
                quality=f_qual or "Unknown",
                codec=codec or "Unknown",
                lang=f_lang or "Unknown",
                username=bot_username,
                delete_minutes=delete_minutes,
            )
        except Exception as error:  # an admin's typo must not stop every delivery
            logger.warning("Caption template ignored: %s", type(error).__name__)

    f_lang, _ = extract_attributes(raw_filename)
    shown_name = _VIDEO_EXT_TAIL_RE.sub("", _clean_file_name(raw_filename)) or raw_filename
    return ui_text.file_caption(shown_name, audio=f_lang if f_lang not in ("Other", "") else None)


FILE_REFRESHING_TEXT = (
    "🔄 <b>This file is being refreshed</b>\n\n"
    "The library is being updated. Please try again a little later."
)


def _default_main_channel_link() -> str:
    """Fallback for the main-channel button (MAIN_CHANNEL_LINK env); '' hides it."""
    return os.getenv("MAIN_CHANNEL_LINK", "").strip()


def _delivery_markup(config: dict):
    """Main channel / New Releases / Request Group URL buttons under a file.

    The main-channel link comes from ``main_channel_link`` in bot_config, else
    the MAIN_CHANNEL_LINK env var. New Releases and Request Group use the same
    config keys as the /start screen (``update_channel``, ``main_group``);
    empty links are left out."""
    links = (
        (ui_text.BTN_MOVIE_HUB, config.get("main_channel_link", _default_main_channel_link())),
        (ui_text.BTN_NEW_RELEASES, config.get("update_channel", "")),
        (ui_text.BTN_REQUEST_GROUP, config.get("main_group", "")),
    )
    row = [InlineKeyboardButton(label, url=url) for label, url in links if url]
    return InlineKeyboardMarkup([row]) if row else None


async def deliver_cached_file(
    client,
    *,
    chat_id,
    user_id: int,
    file_obj_id: str,
    file_data: dict,
    config: dict,
    route: str,
):
    """Use one delivery path for result buttons, deep links and gate retries."""
    guard = delivery_guard(user_id, file_obj_id)
    try:
        await guard.__aenter__()
    except WorkloadRejected as exc:
        await client.send_message(chat_id, exc.public_message)
        return False
    try:
        return await _send_cached_file(
            client,
            chat_id=chat_id,
            user_id=user_id,
            file_obj_id=file_obj_id,
            file_data=file_data,
            config=config,
            route=route,
        )
    finally:
        await guard.__aexit__(None, None, None)


async def _send_cached_file(
    client,
    *,
    chat_id,
    user_id: int,
    file_obj_id: str,
    file_data: dict,
    config: dict,
    route: str,
    warn: bool = True,
):
    """Send one file with its caption and auto-delete job (no rate guard).

    ``warn=False`` skips the per-file delete warning and the GET FILE
    follow-up (season batches send one note for the whole batch)."""
    delete_seconds = int(config.get("auto_delete_time", 300))
    delete_minutes = max(1, delete_seconds // 60)
    caption = _build_caption(config, file_data, delete_minutes, client.me.username)
    protect = bool(config.get("protect_content"))
    if is_stale_file(file_data):
        # The file_id belongs to another bot (a rebind is under way): never
        # try it. Copy from the source channel when the row says where.
        source_chat, source_message = file_data.get("source_chat_id"), file_data.get("source_message_id")
        if not (source_chat and source_message):
            await client.send_message(chat_id, FILE_REFRESHING_TEXT, parse_mode=ParseMode.HTML)
            return False

        def send():
            return client.copy_message(
                chat_id=chat_id,
                from_chat_id=source_chat,
                message_id=source_message,
                protect_content=protect,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=_delivery_markup(config),
            )
    else:
        def send():
            return client.send_cached_media(
                chat_id=chat_id,
                file_id=file_data["file_id"],
                protect_content=protect,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=_delivery_markup(config),
            )
    try:
        sent = await telegram_call(
            send,
            route=route,
            policy=DELIVERY_RETRY,
            retry_safe=True,
            idempotency_key=f"{user_id}:{file_obj_id}",
        )
        warning = None
        try:
            if warn:
                warning = await telegram_call(
                    lambda: client.send_message(
                        chat_id, ui_text.delete_warning(delete_minutes, protect), parse_mode=ParseMode.HTML
                    ),
                    route=f"{route}_warning",
                    policy=INTERACTIVE_RETRY,
                    retry_safe=True,
                    idempotency_key=f"delete-warning:{chat_id}:{sent.id}",
                )
        except Exception as exc:
            logger.warning("Delete warning failed route=%s file=%s: %s", route, file_obj_id, exc)
        try:
            await _auto_delete_file(
                sent,
                file_data["file_name"],
                client.me.username,
                delete_seconds,
                warning_msg=warning,
                file_obj_id=file_obj_id if warn else None,
            )
        except Exception as exc:
            logger.error("Auto-delete scheduling failed route=%s file=%s: %s", route, file_obj_id, exc)
        return True
    except (
        FileIdInvalid,
        FileReferenceEmpty,
        FileReferenceExpired,
        FileReferenceInvalid,
        MediaEmpty,
        MediaInvalid,
    ) as exc:
        # Telegram refused the file_id (wrong bot, expired reference...). That
        # does not prove the file is gone: hide the row until a rebind run
        # gives it a working file_id, never delete it here.
        await db.mark_file_needs_rebind(file_data["file_id"])
        await client.send_message(chat_id, FILE_REFRESHING_TEXT, parse_mode=ParseMode.HTML)
        logger.warning("Cached file marked needs_rebind file=%s: %s", file_obj_id, type(exc).__name__)
        return False
    except Exception as exc:
        await client.send_message(chat_id, "❌ Could not send this file right now. Please try again.")
        logger.error("Cached file delivery failed route=%s file=%s: %s", route, file_obj_id, exc)
        return False


RESULTS_PER_PAGE = 10
MAX_SESSION_RESULTS = 300  # per-session memory bound (30 pages)


def _page_window(results: list, page: int, per_page: int = RESULTS_PER_PAGE):
    """Clamp ``page`` and return ``(page_files, page, total_pages)``."""
    total_pages = max(1, (len(results) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    return results[page * per_page : (page + 1) * per_page], page, total_pages


def _nav_row(prefix: str, session_id: str, page: int, total_pages: int) -> list:
    """``[Back] [x / y] [Next]`` (0-based ``page``): Back is left out on the
    first page, Next on the last, the whole row when there is one page. The
    middle button is a silent no-op; Next is blue. Callback data carries the
    page total so the tap's "Page 2 of 9" toast needs no database read."""
    if total_pages <= 1:
        return []
    nav = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                ui_text.BACK,
                callback_data=f"{prefix}#{session_id}#{page - 1}#{total_pages}",
                style=ButtonStyle.PRIMARY,
            )
        )
    nav.append(InlineKeyboardButton(ui_text.page_label(page + 1, total_pages), callback_data="ignore"))
    if page < total_pages - 1:
        nav.append(
            InlineKeyboardButton(
                ui_text.NEXT,
                callback_data=f"{prefix}#{session_id}#{page + 1}#{total_pages}",
                style=ButtonStyle.SUCCESS,
            )
        )
    return nav


def results_markup(rows):
    """Result keyboards keep the 3-button page row and the 4-button filter
    rows on one line (file rows are single buttons, so no reflow is needed)."""
    return _RawKeyboardMarkup([row for row in rows if row])


def _result_file_button(file_doc: dict, session_id: str):
    return InlineKeyboardButton(
        _file_button_label(file_doc),
        # The session id lets an old button answer "Request expired".
        callback_data=f"sendfile#{file_doc['_id']}#{session_id}",
    )


def _build_result_buttons(results: list, session_id: str, page: int, per_page: int = RESULTS_PER_PAGE):
    """One file per row (``size · name``) plus the page row."""
    page_files, page, total_pages = _page_window(results, page, per_page)
    buttons = [[_result_file_button(file_doc, session_id)] for file_doc in page_files]
    nav = _nav_row("page", session_id, page, total_pages)
    if nav:
        buttons.append(nav)
    return buttons, page, total_pages


# ── DM filters (language / quality) ──────────────────────────────────────────
# Priority order: the first three present languages get a button beside "All".
FILTER_LANGUAGES = ("Malayalam", "Tamil", "Hindi", "English", "Telugu", "Kannada")
FILTER_QUALITIES = ("1080p", "720p", "480p")
MAX_FILTER_LANGUAGES = 3
_FILTER_LANG_RES = [(language, pattern) for language, pattern in _LANG_RES if language in FILTER_LANGUAGES]


def _file_languages(name: str) -> set:
    """Every filter language named in the file (multi-audio files match each)."""
    normalized = re.sub(r"[._\-–—]+", " ", str(name or ""))
    return {language for language, pattern in _FILTER_LANG_RES if pattern.search(normalized)}


def _file_quality(name: str) -> str:
    return extract_attributes(str(name or ""))[1]


def _apply_filters(results: list, lang: str | None = None, qual: str | None = None) -> list:
    if not lang and not qual:
        return list(results)
    return [
        file_doc
        for file_doc in results
        if (not lang or lang in _file_languages(file_doc.get("file_name", "")))
        and (not qual or _file_quality(file_doc.get("file_name", "")) == qual)
    ]


def _useful_options(counts: Counter, order, total: int) -> list:
    """Options present in the set, only when choosing one would change it."""
    present = [option for option in order if counts[option]]
    if len(present) > 1 or (present and counts[present[0]] < total):
        return present
    return []


def _language_options(results: list) -> list:
    counts = Counter(l for f in results for l in _file_languages(f.get("file_name", "")))
    return _useful_options(counts, FILTER_LANGUAGES, len(results))[:MAX_FILTER_LANGUAGES]


def _quality_options(results: list) -> list:
    counts = Counter(_file_quality(f.get("file_name", "")) for f in results)
    return _useful_options(counts, FILTER_QUALITIES, len(results))


def _filter_button(text: str, data: str, selected: bool):
    return InlineKeyboardButton(
        ui_text.SELECTED_MARK + text if selected else text,
        callback_data=data,
        
    )


def _filter_rows(results: list, session_id: str, lang: str | None = None, qual: str | None = None) -> list:
    """Language row from the whole result set; quality row from the files of
    the selected language. The selected option is ticked and blue."""
    rows = []
    langs = _language_options(results)
    if lang and lang not in langs:
        langs = langs[: MAX_FILTER_LANGUAGES - 1] + [lang]
    if langs:
        rows.append(
            [_filter_button(ui_text.FILTER_ALL, f"rf#{session_id}#l#*", not lang)]
            + [_filter_button(option, f"rf#{session_id}#l#{option}", option == lang) for option in langs]
        )
    quals = _quality_options(_apply_filters(results, lang))
    if qual and qual not in quals:
        quals = [option for option in FILTER_QUALITIES if option in quals or option == qual]
    if quals:
        rows.append(
            [_filter_button(ui_text.FILTER_ANY, f"rf#{session_id}#q#*", not qual)]
            + [_filter_button(option, f"rf#{session_id}#q#{option}", option == qual) for option in quals]
        )
    return rows


# ── TMDB card subject (accuracy rule) ────────────────────────────────────────
_QUERY_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_QUERY_SEASON_WORDS = {"season", "seasons", "episode", "episodes"}
_RESOLUTION_RE = re.compile(r"\d{3,4}p", re.IGNORECASE)


def _query_title_keys(query: str | None, title: str):
    """``(keys, year)`` from the query: its normalised title with the year
    and SxxEyy/season words removed, with and without language/quality
    words. A 4-digit number that is part of ``title`` ("1917") is no year."""
    text = _TITLE_SEP_RE.sub(" ", str(query or ""))
    text = _SERIES_RE.sub(" ", _EPISODE_NUM_RE.sub(" ", text))
    title_words = set(re.findall(r"[a-z0-9]+", title.casefold()))
    year, words = None, []
    for token in re.findall(r"\w+", text):
        low = token.casefold()
        if _QUERY_YEAR_RE.fullmatch(low) and low not in title_words:
            year = low
        elif low not in _QUERY_SEASON_WORDS:
            words.append(token)
    plain = " ".join(words)
    bare = plain
    for _, pattern in _LANG_RES + _QUAL_RES:
        bare = pattern.sub(" ", bare)
    bare = " ".join(word for word in bare.split() if not _RESOLUTION_RE.fullmatch(word))
    return {tmdb.normalize_title(plain), tmdb.normalize_title(bare)}, year


def _card_subject(results: list, query: str | None):
    """``(title, year, kind, langs)`` for the DM card, or None unless certain.

    The dominant title (at least half of the video files, no tie, not also
    present as the other kind) must equal the query's own title. All dated
    files of it must carry one year, and that year must be on at least half
    of them or come from the query; anything else means no card. ``langs``
    are the TMDB language codes of that title's files, so a Tamil file picks
    the Tamil-original film when several same-title entries share the year."""
    entries = []
    for file_doc in results:
        if _is_subtitle(file_doc):
            continue
        name = file_doc.get("file_name", "")
        marker = _SERIES_RE.search(name)
        if marker:
            title, year = _display_title(name[: marker.start()])
            year = year or _display_title(name)[1]
            kind = "tv"
        else:
            title, year = _display_title(name)
            kind = "movie"
        key = tmdb.normalize_title(title)
        if key:
            langs = {tmdb.LANGUAGE_CODES[lang] for lang in _file_languages(name)
                     if lang in tmdb.LANGUAGE_CODES}
            entries.append((key, kind, title, year, langs))
    if not entries:
        return None
    ranked = Counter(entry[:2] for entry in entries).most_common(2)
    (key, kind), top = ranked[0]
    if (len(ranked) > 1 and ranked[1][1] == top) or top * 2 < len(entries):
        return None
    if any(entry[0] == key and entry[1] != kind for entry in entries):
        return None  # "Fargo" the film and the series: ambiguous
    mine = [entry for entry in entries if entry[0] == key and entry[1] == kind]
    title = Counter(entry[2] for entry in mine).most_common(1)[0][0]
    query_keys, query_year = _query_title_keys(query, title)
    if key not in query_keys:
        return None  # "kgf chapter 2" never gets part 1, "premam" never Premalu
    years = Counter(entry[3] for entry in mine if entry[3])
    if len(years) > 1:
        return None  # e.g. Drishyam 2013 and its 2015 remake
    file_year = next(iter(years), None)
    langs = tuple(sorted(set().union(*(entry[4] for entry in mine))))
    if query_year:
        if file_year and file_year != query_year:
            return None
        return title, query_year, kind, langs
    if not file_year or years[file_year] * 2 < len(mine):
        return None  # one dated file among many undated ones proves nothing
    return title, file_year, kind, langs


async def _lookup_results_card(results: list, query: str | None):
    """Card dict or None. Bounded by tmdb.CARD_TIMEOUT; never raises."""
    if not tmdb.tmdb_configured():
        return None
    subject = _card_subject(results, query)
    if not subject:
        return None
    try:
        return await tmdb.lookup_card(*subject)
    except Exception as exc:
        logger.warning("Results card lookup failed: %s", type(exc).__name__)
        return None


# ── Season batch ("Send all episodes") ───────────────────────────────────────
SEND_ALL_MAX = 30
SEND_ALL_GAP_SECONDS = 1.0
_TWO_GB = 2 * 1024**3
_SEND_ALL_QUALITY = ("1080p", "720p")


def _episode_key(name: str):
    key = _series_sort_key({"file_name": name})
    if key[0] != 0 or key[3] <= 0:
        return None
    return key[1], key[2], key[3]  # show, season, episode


def _season_episodes(results: list, query: str | None) -> list:
    """``[(episode, file)]`` when the results are one season of one series.

    With a season in the query ("breaking bad s01") files of other seasons,
    movies and minority shows are ignored; without one, every video result
    must be an episode of the same show and season. A query naming an
    episode never qualifies."""
    query = query or ""
    if _EPISODE_NUM_RE.search(query):
        return []
    season_match = _SEASON_NUM_RE.search(query)
    wanted = int(season_match.group(1)) if season_match else None
    episodes = []
    for file_doc in results:
        if _is_subtitle(file_doc):
            continue
        key = _episode_key(file_doc.get("file_name", ""))
        if key is None:
            if wanted is None:
                return []
            continue
        if wanted is None or key[1] == wanted:
            episodes.append((key, file_doc))
    if wanted is not None and episodes:
        ranked = Counter(key[0] for key, _ in episodes).most_common(2)
        if len(ranked) > 1 and ranked[1][1] == ranked[0][1]:
            return []
        episodes = [(key, f) for key, f in episodes if key[0] == ranked[0][0]]
    if len({key[0] for key, _ in episodes}) != 1 or len({key[1] for key, _ in episodes}) != 1:
        return []
    if len({key[2] for key, _ in episodes}) < 2:
        return []
    return [(key[2], file_doc) for key, file_doc in episodes]


def _pick_episode_files(results: list, query: str | None, lang=None, qual=None) -> list:
    """One file per episode, in episode order, at most SEND_ALL_MAX.

    Files matching the selected filter are preferred (both, then language,
    then quality); among them the largest video up to 2 GB wins, or the
    smallest when every copy is larger."""
    by_episode = {}
    for episode, file_doc in _season_episodes(results, query):
        by_episode.setdefault(episode, []).append(file_doc)
    picks = []
    for episode in sorted(by_episode)[:SEND_ALL_MAX]:
        files = by_episode[episode]
        candidates = (
            _apply_filters(files, lang, qual),
            _apply_filters(files, lang),
            _apply_filters(files, None, qual),
        )
        pool = next((narrowed for narrowed in candidates if narrowed), files)
        if not qual:
            # "Any" quality: a 1080p copy, then 720p, before a 2160p one.
            pool = next((p for q in _SEND_ALL_QUALITY if (p := _apply_filters(pool, None, q))), pool)
        fitting = [f for f in pool if _file_size(f) <= _TWO_GB]
        picks.append(max(fitting, key=_file_size) if fitting else min(pool, key=_file_size))
    return picks


def _file_size(file_doc: dict) -> int:
    return int(file_doc.get("file_size", 0) or 0)


def _slim_result(file_doc: dict) -> dict:
    """Only what buttons and paging need, so large sessions stay small."""
    return {
        "_id": file_doc["_id"],
        "file_name": file_doc.get("file_name", ""),
        "file_size": int(file_doc.get("file_size", 0) or 0),
    }


async def search_all_results(query: str) -> dict:
    """Uncapped search shared by DM, group and deep-link searches.

    Fuzzy-ranked matches come first (our ranking and series ordering), then
    every other indexed token match. ``total`` is the number of listed files,
    or the count cap with ``capped`` set when more exist ("1000+").
    """
    data = await db.get_full_search_results(query)
    if data.get("incomplete") and not data.get("ranked"):
        # Not "no results": a database was too slow or offline.
        raise WorkloadRejected("The library is busy right now. Please search again in a moment.")

    def _order():
        seen = set()
        return _subtitles_last(
            _sort_results(data.get("ranked") or [], seen, query)
            + _sort_results(data.get("extra") or [], seen, query)
        )

    # Sorting up to 1,000 results is CPU work; keep it off the event loop.
    ordered = await asyncio.to_thread(_order)
    results = [_slim_result(file_doc) for file_doc in ordered]
    capped = bool(data.get("capped")) and bool(results)
    total = max(len(results), int(data.get("total") or 0)) if capped else len(results)
    # Sessions store at most MAX_SESSION_RESULTS; ``total`` stays the true count.
    return {"results": results[:MAX_SESSION_RESULTS], "total": total, "capped": capped}


def _expired_markup(bot_username: str, file_obj_id: str):
    url = f"https://t.me/{bot_username}?start=file_{file_obj_id}"
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(ui_text.BTN_GET_FILE, url=url)]]
    )


async def send_request_expired(client, chat_id, file_obj_id: str):
    """Old results button: "Request expired" with a GET FILE deep link."""
    return await client.send_message(
        chat_id,
        ui_text.request_expired_text(),
        reply_markup=_expired_markup(client.me.username, file_obj_id),
        parse_mode=ParseMode.HTML,
    )


def _build_dm_rows(data: dict, session_id: str, page: int):
    """DM keyboard: filter rows, file rows, [More files], [Send all], page row.

    Returns ``(rows, filtered_results, page, total_pages)``."""
    all_results = data["results"]
    lang, qual = data.get("flt_lang"), data.get("flt_qual")
    results = _apply_filters(all_results, lang, qual)
    page_files, page, total_pages = _page_window(results, page)
    rows = _filter_rows(all_results, session_id, lang, qual)
    rows += [[_result_file_button(file_doc, session_id)] for file_doc in page_files]
    if data.get("release_after") and page == total_pages - 1:
        rows.append([InlineKeyboardButton("More files", callback_data=f"relmore#{session_id}")])
    if _season_episodes(all_results, data.get("query")):
        # The count rides in the data for the tap's toast (no database read).
        count = len(_pick_episode_files(all_results, data.get("query"), lang, qual))
        rows.append(
            [
                InlineKeyboardButton(
                    ui_text.BTN_SEND_ALL, callback_data=f"sendall#{session_id}#{count}"
                )
            ]
        )
    rows.append(_nav_row("page", session_id, page, total_pages))
    return rows, results, page, total_pages


def _dm_results_text(data: dict, results: list, page: int, total_pages: int) -> str:
    """Card text when a certain TMDB match is stored in the session, else the
    text header in the same style. Counts follow the active filter."""
    lang, qual = data.get("flt_lang"), data.get("flt_qual")
    all_results = data["results"]
    if lang or qual:
        # Over a capped session the filtered count is a lower bound: "120+".
        more = bool(data.get("capped")) or int(data.get("total") or 0) > len(all_results)
        count, shown = len(results), None
    else:
        count = max(len(all_results), int(data.get("total") or 0))
        more = bool(data.get("capped"))
        shown = len(all_results) if count > len(all_results) else None
    note = " · ".join(value for value in (lang, qual) if value)
    card = data.get("card")
    if card:
        return ui_text.results_card_text(card, count, page + 1, total_pages, more, shown, note)
    return ui_text.results_header_text(data.get("query", ""), count, page + 1, total_pages, more, shown, note)


async def _render_results_view(
    client, message, session_id: str, page: int, data: dict, user_id=None, initial: bool = False
):
    """Render a DM results screen: poster card (photo + caption) or text.

    A photo message is updated with edit_caption (caption + keyboard in one
    call); the first render replaces the search indicator, sending the
    poster when the session holds a certain TMDB card."""
    rows, results, page, total_pages = _build_dm_rows(data, session_id, page)
    caption = _dm_results_text(data, results, page, total_pages)
    markup = results_markup(rows)
    poster = (data.get("card") or {}).get("poster")

    is_media_msg = bool(
        getattr(message, "photo", None)
        or getattr(message, "video", None)
        or getattr(message, "animation", None)
        or getattr(message, "document", None)
        or getattr(message, "sticker", None)
    )

    try:
        if getattr(message, "photo", None) and not initial:
            await telegram_call(
                lambda: message.edit_caption(caption, parse_mode=ParseMode.HTML, reply_markup=markup),
                route="private_search_results_caption",
                policy=INTERACTIVE_RETRY,
                retry_safe=True,
                idempotency_key=f"search-caption:{message.chat.id}:{message.id}:{page}",
            )
            return message
        if is_media_msg or (initial and poster):
            chat_id = message.chat.id
            await message.delete()
            if poster:
                try:
                    return await telegram_call(
                        lambda: client.send_photo(
                            chat_id, poster, caption=caption, reply_markup=markup, parse_mode=ParseMode.HTML
                        ),
                        route="private_search_results_photo",
                        policy=INTERACTIVE_RETRY,
                        retry_safe=True,
                        idempotency_key=f"search-photo:{chat_id}:{session_id}",
                    )
                except Exception as exc:
                    # A poster Telegram cannot fetch must never hide the results.
                    logger.warning("Results poster failed, sending text: %s", exc)
            return await telegram_call(
                lambda: client.send_message(
                    chat_id, caption, reply_markup=markup, parse_mode=ParseMode.HTML, **_no_preview()
                ),
                route="private_search_results_send",
                policy=INTERACTIVE_RETRY,
                retry_safe=True,
                idempotency_key=f"search-results:{chat_id}:{session_id}:{page}",
            )
        else:
            await telegram_call(
                lambda: message.edit_text(
                    text=caption,
                    reply_markup=markup,
                    parse_mode=ParseMode.HTML,
                    **_no_preview(),
                ),
                route="private_search_results_edit",
                policy=INTERACTIVE_RETRY,
                retry_safe=True,
                idempotency_key=f"search-edit:{message.chat.id}:{message.id}:{page}",
            )
            return message
    except MessageNotModified:
        return message
    except Exception as e:
        logger.error(f"_render_results_view error: {e}")
        return message


async def show_results(client, message, session_id, page):
    """First render of a DM search (text search and /start deep links).

    The TMDB card is resolved once here and stored in the session, so paging
    and filter taps never call TMDB."""
    data = await db.get_search(session_id)
    if not data:
        try:
            await message.edit_text(ui_text.request_expired_text(), parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return
    if "card" not in data:
        data["card"] = await _lookup_results_card(data["results"], data.get("query"))
        await db.save_search(session_id, data)
    return await _render_results_view(client, message, session_id, page, data, initial=True)


route_menu = show_results


@Client.on_message(
    filters.text
    & filters.private
    & ~filters.command(
        [
            "start",
            "help",
            "admin",
            "broadcast",
            "broadcast_status",
            "ban",
            "unban",
            "reset_db",
            "update",
            "request",
            "filesearch",
            "stats",
            "cancel",
            "reset_index_progress",
            "confirm_reset",
        ]
    )
)
async def auto_filter(client: Client, message: Message, manual_query=None):
    if not manual_query and (message.text or "").lstrip().startswith("/"):
        # Commands belong to command handlers. A deny-list can never stay
        # complete because Telegram also supports /command@botname and new
        # admin commands are added over time. Never verify, search,
        # rate-limit or log slash-prefixed text as a missing movie.
        return

    user_id = message.from_user.id

    access = await enforce_user_action(message, "search")
    if not access.allowed:
        return
    config = access.config

    if manual_query:
        query = manual_query
    else:
        raw = message.text
        query = clean_query(raw)
        if len(raw.strip()) < 2 or raw.strip().lower() in IGNORE_WORDS:
            main_group = config.get("main_group", "")
            return await message.reply_text(
                f"<b>Type a movie or series name to search!</b>",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📝 Request Here", url=main_group)]])
                if main_group
                else None,
                reply_parameters=None,
                parse_mode=ParseMode.HTML,
            )

    if not query:
        return

    try:
        query = validate_search_query(query)
        await enforce_search_rate_limits(user_id)
    except WorkloadRejected as exc:
        return await message.reply_text(exc.public_message, reply_parameters=None)

    indicator = await show_search_indicator(client, message.chat.id)
    start_time = time.time()
    try:
        async with search_slot("private_search"):
            found = await search_all_results(query)
        results = found["results"]
    except WorkloadRejected as exc:
        await remove_search_indicator(indicator)
        return await message.reply_text(exc.public_message, reply_parameters=None)
    except Exception:
        await remove_search_indicator(indicator)
        raise

    if not results:
        await remove_search_indicator(indicator)
        google_url = f"https://www.google.com/search?q={quote(query)}"
        safe_query = query[:40]

        should_alert = await db.log_missed_search(query, user_id)
        if should_alert:
            try:
                supervisor.spawn(
                    send_smart_log(
                        client,
                        "❌ <b>#MissedSearch</b>\n\n"
                        f"🎬 <code>{_html(query)}</code>\n"
                        f"👤 {html_user_mention(message.from_user)}\n"
                        "📍 Private Chat",
                        parse_mode=ParseMode.HTML,
                    ),
                    key=f"log:missed-private:{user_id}:{time.monotonic_ns()}",
                    owner="filter",
                    drain_on_shutdown=True,
                )
            except TaskConflict:
                logger.info("Missed-search log skipped during shutdown")

        suggestions = await db.get_prefix_suggestions(query, limit=3)
        sug_row = []
        for sug in suggestions:
            safe_sug = re.sub(r"[^a-zA-Z0-9]", "_", sug)[:40]
            suggestion_title, _ = _display_title(sug)
            sug_row.append(
                InlineKeyboardButton(
                    f"💡 {suggestion_title[:20]}",
                    url=f"https://t.me/{client.me.username}?start=search_{safe_sug}",
                )
            )

        sug_buttons = [sug_row] if sug_row else []
        sug_buttons += [
            [
                InlineKeyboardButton(
                    "📝 Request This Movie", callback_data=callback_data("reqmovie#", safe_query)
                ),
                InlineKeyboardButton("🔎 Google", url=google_url),
            ],
            [InlineKeyboardButton("⌂ Back to Home", callback_data="start_home")],
        ]

        no_results_msg = await message.reply_text(
            ui_text.no_results_text(query),
            reply_markup=InlineKeyboardMarkup(sug_buttons),
            parse_mode=ParseMode.HTML,
            **_no_preview(),
        )
        # Previously left in chat forever — no cleanup path existed for a
        # PM no-results screen. Reuses the same auto-delete/ manual_query
        # convention as a successful search so the two behave consistently.
        await _auto_delete_search(no_results_msg, message, manual_query)
        return

    time_taken = time.time() - start_time
    await db.clear_old_searches()

    session_id = secrets.token_urlsafe(9)

    session_data = {
        "results": results,
        "total": found["total"],
        "capped": found["capped"],
        "query": query,
        "speed": f"{time_taken:.3f}s",
        "time": time.time(),
        "auto_delete_time": int(config.get("auto_delete_time", 300)),
        "user_id": user_id,
        "first_name": message.from_user.first_name or "",
    }
    await db.save_search(session_id, session_data)

    result_msg = await show_results(client, indicator, session_id, 0)
    await _auto_delete_search(result_msg or indicator, message, manual_query)


@Client.on_callback_query(filters.regex(r"^page#"))
@interactive_callback("search_pagination", ack=False)
async def handle_pagination(client: Client, callback: CallbackQuery):
    # page#<session>#<page>[#<total>]: the readiness gate leaves this one
    # unanswered, so the toast is the first awaitable on every path.
    parts = callback.data.split("#")
    try:
        session_id, page = parts[1], int(parts[2])
        total = int(parts[3]) if len(parts) > 3 else None
    except (IndexError, ValueError):
        await answer_callback_safely(callback)
        return
    await answer_callback_safely(callback, ui_text.page_toast(page + 1, total))
    if not (await enforce_user_action(callback, "search_navigation")).allowed:
        return

    data = await db.get_search(session_id)
    if not data:
        await answer_callback_safely(callback, "⚠️ Session expired.", show_alert=True)
        return
    if data.get("user_id") not in (None, callback.from_user.id):
        await answer_callback_safely(callback, "This search belongs to another user.", show_alert=True)
        return

    await _render_results_view(
        client, callback.message, session_id, page, data, user_id=callback.from_user.id
    )


@Client.on_callback_query(filters.regex(r"^relmore#"))
@interactive_callback("release_pagination")
async def handle_release_more(client, callback):
    if not (await enforce_user_action(callback, "search_navigation")).allowed:
        return
    session_id = callback.data.split("#", 1)[1]
    data = await db.get_search(session_id)
    if not data or data.get("user_id") != callback.from_user.id:
        return await answer_callback_safely(callback, "Open the release link again.", show_alert=True)
    if not data.get("release_after"):
        return
    from plugins.live_library import release_file_page

    async with search_slot("release_pagination"):
        results, cursor = await release_file_page(data["release_key"], data["release_after"])
    data.update(results=results, release_after=cursor, time=time.time())
    await db.save_search(session_id, data)
    await _render_results_view(client, callback.message, session_id, 0, data)


@Client.on_callback_query(filters.regex(r"^rf#"))
@interactive_callback("search_filter", ack=False)
async def handle_result_filter(client: Client, callback: CallbackQuery):
    """rf#<session>#l|q#<value or *>: filter the DM results in place, page 1."""
    # Not pre-answered by the readiness gate: validate in memory, then the
    # toast ("Filter: Tamil") is the first awaitable on every path.
    parts = callback.data.split("#")
    allowed = {"l": FILTER_LANGUAGES, "q": FILTER_QUALITIES}
    if len(parts) != 4 or parts[2] not in allowed or (parts[3] != "*" and parts[3] not in allowed[parts[2]]):
        await answer_callback_safely(callback)
        return
    _, session_id, kind, value = parts
    await answer_callback_safely(callback, ui_text.filter_toast(kind, None if value == "*" else value))
    if not (await enforce_user_action(callback, "search_navigation")).allowed:
        return
    data = await db.get_search(session_id)
    if not data:
        await answer_callback_safely(callback, "⚠️ Session expired.", show_alert=True)
        return
    if data.get("user_id") not in (None, callback.from_user.id):
        await answer_callback_safely(callback, "This search belongs to another user.", show_alert=True)
        return
    value = None if value == "*" else value
    if kind == "l":
        data["flt_lang"] = value
        # A quality the new language lacks would leave an empty page.
        if data.get("flt_qual") and not _apply_filters(data["results"], value, data["flt_qual"]):
            data["flt_qual"] = None
    else:
        data["flt_qual"] = value
    data["time"] = time.time()
    await db.save_search(session_id, data)
    await _render_results_view(client, callback.message, session_id, 0, data, user_id=callback.from_user.id)


SEND_ALL_COOLDOWN_SECONDS = 120


async def _send_episode_batch(client, chat_id, user_id: int, picks: list, config: dict, total: int = 0):
    """Send the picked episodes one by one, >= SEND_ALL_GAP_SECONDS apart.

    Files keep the normal caption and auto-delete job (no per-file GET FILE
    follow-up); the batch note is deleted with them. The first failed file
    stops the batch. FloodWait is handled inside telegram_call (DELIVERY_RETRY)."""
    delete_seconds = int(config.get("auto_delete_time", 300))
    minutes = max(1, delete_seconds // 60)
    files = []
    for file_doc in picks:
        file_obj_id = str(file_doc["_id"])
        file_data = await db.get_file(file_obj_id)
        if file_data:
            files.append((file_obj_id, file_data))
    if not files:
        await client.send_message(chat_id, "⚠️ These files are no longer available. Please search again.")
        return
    total = max(total, len(picks))
    # The 30-file cap or missing files leave episodes out: say "N of M".
    count = len(files) if len(files) == total else f"{len(files)} of {total}"
    try:
        note = await client.send_message(
            chat_id, ui_text.sending_episodes_text(count, minutes), parse_mode=ParseMode.HTML
        )
        await db.schedule_deletion(note.chat.id, note.id, delete_seconds)
    except Exception as exc:
        logger.warning("Send-all note or its deletion failed: %s", exc)
    for index, (file_obj_id, file_data) in enumerate(files):
        if index:
            await asyncio.sleep(SEND_ALL_GAP_SECONDS)
        sent = await _send_cached_file(
            client,
            chat_id=chat_id,
            user_id=user_id,
            file_obj_id=file_obj_id,
            file_data=file_data,
            config=config,
            route="send_all_episodes",
            warn=False,
        )
        if not sent:
            try:
                await client.send_message(
                    chat_id, f"Stopped after {index} of {len(files)}; tap Send all to retry."
                )
            except Exception as exc:
                logger.warning("Send-all stop note failed: %s", exc)
            return


async def start_episode_batch(client, chat_id, user_id: int, session_id: str, config: dict, data=None):
    """Post-gate tail of Send all (picks, one delivery token, spawn), shared
    with the force-join paths in req_fsub, which pass no ``data``."""
    if data is None:
        data = await db.get_search(session_id)
        if not data:
            await client.send_message(chat_id, ui_text.request_expired_text(), parse_mode=ParseMode.HTML)
            return
    if data.get("user_id") not in (None, user_id):
        return
    results, query = data["results"], data.get("query")
    picks = _pick_episode_files(results, query, data.get("flt_lang"), data.get("flt_qual"))
    if not picks:
        return
    try:
        # One delivery-rate token for the batch; the task key below stops double taps.
        async with delivery_guard(user_id, f"season:{session_id}"):
            pass
    except WorkloadRejected as exc:
        await client.send_message(chat_id, exc.public_message)
        return
    total = len({episode for episode, _ in _season_episodes(results, query)})
    try:
        supervisor.spawn(
            _send_episode_batch(client, chat_id, user_id, picks, config, total),
            key=f"sendall:{user_id}",
            owner="filter",
        )
    except TaskConflict:
        await client.send_message(chat_id, "📦 Episodes are already being sent. Please wait.")


def _in_group(callback) -> bool:
    """Files go to private chats only; callback data can be made up by a client."""
    return getattr(callback.message.chat, "type", None) in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL)


@Client.on_callback_query(filters.regex(r"^sendall#"))
async def send_all_episodes(client: Client, callback: CallbackQuery):
    """sendall#<session>[#<count>]: one force-join check, then the whole season."""
    user_id = callback.from_user.id
    # In-memory (no I/O), so the spinner is still answered at once; the
    # readiness gate leaves this callback for us to answer exactly once.
    wait = await local_state.cooldown("sendall", user_id, SEND_ALL_COOLDOWN_SECONDS)
    if wait:
        await answer_callback_safely(
            callback, f"Please wait {wait}s before sending another season.", show_alert=True
        )
        return
    parts = callback.data.split("#")
    count = parts[2] if len(parts) > 2 and parts[2].isdigit() else None
    await answer_callback_safely(callback, ui_text.send_all_toast(count))
    if _in_group(callback):
        return
    if not (await enforce_user_action(callback, "file_delivery")).allowed:
        return
    session_id = parts[1] if len(parts) > 1 else ""
    chat_id = callback.message.chat.id
    async with interactive_slot("send_all_episodes"):
        data = await db.get_search(session_id)
        if not data:
            await callback.message.reply_text(ui_text.request_expired_text(), parse_mode=ParseMode.HTML)
            return
        if data.get("user_id") not in (None, user_id):
            return
        if not _season_episodes(data["results"], data.get("query")):
            return
        # After joining, req_fsub sends the whole batch for this id (<= 64 bytes as callback data).
        if not await check_verification_gates(client, callback, f"sendall_{session_id}"):
            await local_state.delete("sendall", user_id)  # nothing was sent: no waiting time
            return
        access = await enforce_user_action(callback, "file_delivery")
        if not access.allowed:
            return
        await start_episode_batch(client, chat_id, user_id, session_id, access.config, data)


@Client.on_callback_query(filters.regex(r"^ignore$"))
async def handle_ignore(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback)


@Client.on_callback_query(filters.regex(r"^sendfile#"))
async def send_movie_file(client: Client, callback: CallbackQuery):
    # Absolute first awaitable: release Telegram's callback spinner (with the
    # toast) before policy, MongoDB, verification, or delivery work begins.
    await answer_callback_safely(callback, ui_text.TOAST_SENDING_FILE)
    if _in_group(callback):
        return
    if not (await enforce_user_action(callback, "file_delivery")).allowed:
        return
    # sendfile#<file>[#<session>]; buttons from before sessions were added
    # carry no session and keep delivering directly.
    parts = callback.data.split("#")
    file_obj_id = parts[1]
    session_id = parts[2] if len(parts) > 2 else None
    async with interactive_slot("file_delivery_callback"):
        file_data = await db.get_file(file_obj_id)

        if not file_data:
            await callback.message.reply_text("⚠️ File no longer available. Please search again.")
            return

        if session_id and not await db.get_search(session_id):
            await send_request_expired(client, callback.message.chat.id, file_obj_id)
            return

        if not await check_verification_gates(client, callback, file_obj_id):
            return

        access = await enforce_user_action(callback, "file_delivery")
        if not access.allowed:
            return

        config = access.config
        await deliver_cached_file(
            client,
            chat_id=callback.message.chat.id,
            user_id=callback.from_user.id,
            file_obj_id=file_obj_id,
            file_data=file_data,
            config=config,
            route="file_delivery_callback",
        )
