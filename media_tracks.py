"""Audio languages and picture size read from the start of a Matroska file.

Only the first megabyte is fetched; its track list names every audio track.
Other containers (MP4, AVI, archives) give nothing.
"""

import asyncio
import logging

logger = logging.getLogger(__name__)

READ_TIMEOUT = 10
LANGUAGE_NAMES = {
    "mal": "Malayalam", "ml": "Malayalam", "tam": "Tamil", "ta": "Tamil", "tel": "Telugu", "te": "Telugu",
    "hin": "Hindi", "hi": "Hindi", "eng": "English", "en": "English", "kan": "Kannada", "kn": "Kannada",
    "ben": "Bengali", "bn": "Bengali", "mar": "Marathi", "mr": "Marathi", "pan": "Punjabi", "pa": "Punjabi",
    "guj": "Gujarati", "gu": "Gujarati", "jpn": "Japanese", "ja": "Japanese", "kor": "Korean", "ko": "Korean",
    "fre": "French", "fra": "French", "fr": "French", "spa": "Spanish", "es": "Spanish",
    "ger": "German", "deu": "German", "de": "German", "chi": "Chinese", "zho": "Chinese", "zh": "Chinese",
}
_EBML, _SEGMENT, _TRACKS, _ENTRY, _TYPE = 0x1A45DFA3, 0x18538067, 0x1654AE6B, 0xAE, 0x83
_LANG, _LANG_BCP47, _VIDEO, _WIDTH, _HEIGHT = 0x22B59C, 0x22B59D, 0xE0, 0xB0, 0xBA
_RESOLUTIONS = {"4K", "1080p", "720p", "480p"}


def _number(data, pos, keep_marker):
    first = data[pos]
    length = 9 - first.bit_length()
    if not first or length > 8 or pos + length > len(data):
        raise ValueError("truncated")
    value = int.from_bytes(data[pos: pos + length], "big")
    if not keep_marker:
        bits = 7 * length
        value &= (1 << bits) - 1
        if value == (1 << bits) - 1:
            value = None  # unknown size
    return value, pos + length


def _elements(data, pos=0, end=None):
    end = len(data) if end is None else min(end, len(data))
    while pos < end:
        try:
            element, start = _number(data, pos, True)
            size, start = _number(data, start, False)
        except (ValueError, IndexError):
            return
        stop = end if size is None else start + size
        yield element, start, stop
        pos = stop


def parse_tracks(data: bytes) -> dict:
    """``{"audio": [language name or None per track], "quality": str or None}``."""
    result = {"audio": [], "quality": None}
    if not data.startswith(b"\x1aE\xdf\xa3"):
        return result
    for element, start, stop in _elements(data):
        if element != _SEGMENT:
            continue
        for child, c_start, c_stop in _elements(data, start, stop):
            if child != _TRACKS or c_stop > len(data):
                continue
            for entry, e_start, e_stop in _elements(data, c_start, c_stop):
                if entry == _ENTRY:
                    _read_entry(data, e_start, e_stop, result)
            return result
    return result


def _read_entry(data, start, stop, result):
    kind = language = None
    width = height = 0
    for element, s, e in _elements(data, start, stop):
        if element == _TYPE:
            kind = int.from_bytes(data[s:e], "big")
        elif element == _LANG and not language or element == _LANG_BCP47:
            language = data[s:e].decode("ascii", "ignore").strip("\0").lower().split("-")[0]
        elif element == _VIDEO:
            for inner, i_s, i_e in _elements(data, s, e):
                if inner == _WIDTH:
                    width = int.from_bytes(data[i_s:i_e], "big")
                elif inner == _HEIGHT:
                    height = int.from_bytes(data[i_s:i_e], "big")
    if kind == 2:
        # No language element officially means English, but usually means "not set".
        result["audio"].append(LANGUAGE_NAMES.get(language or ""))
    elif kind == 1 and not result["quality"]:
        for name, min_width, min_height in (
            ("4K", 3200, 1900), ("1080p", 1800, 1000), ("720p", 1200, 700), ("480p", 640, 440)
        ):
            if width >= min_width or height >= min_height:
                result["quality"] = name
                break


async def read_tracks(client, file_id) -> dict:
    """parse_tracks() of a stored file. Never raises; empty when unreadable."""
    empty = {"audio": [], "quality": None}
    try:
        async with asyncio.timeout(READ_TIMEOUT):
            async for chunk in client.stream_media(file_id, limit=1):
                return parse_tracks(bytes(chunk))
    except Exception as error:
        logger.info("Track list not read: %s", type(error).__name__)
    return empty


def with_tracks(parsed, tracks) -> dict:
    """``parsed`` with the file's real audio languages and picture size added.

    A single audio track never overrules the language in the file name: it is
    often tagged wrongly."""
    named = [lang for lang in parsed["languages"] if lang not in ("Dual Audio", "Multi Audio")]
    heard = list(dict.fromkeys(lang for lang in tracks["audio"] if lang))
    languages = parsed["languages"]
    if heard and (len(tracks["audio"]) > 1 or not named):
        languages = list(dict.fromkeys(named + heard))
    qualities = parsed["qualities"]
    if tracks["quality"] and not _RESOLUTIONS & set(qualities):
        qualities = sorted({*qualities, tracks["quality"]})
    return {**parsed, "languages": languages, "qualities": qualities}
