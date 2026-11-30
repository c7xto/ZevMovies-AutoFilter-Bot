"""Uploader/channel junk at the start of a file name, for title parsing only.

Many indexed names begin with a tag that is not part of the title:
``MM Leo 2023``, ``NewRelease_Leo_2023``, ``Hotstar Tamil Leo``,
``@handle Leo``, ``[Channel] Leo``. ``strip_title_prefix`` removes such a
prefix so parsed titles, poster lookups and grouping see ``Leo``. The stored
file name is never changed; callers pass a copy.

Conservative by design: a prefix is removed only when real title text
remains after it (a word that is not a year or release metadata), short
tags only in their exact upper-case spelling, and nothing in the middle of
a name is touched.
"""

import re

_SEP = r"[\s._\-–—|:+]+"
# Short upper-case uploader tags seen in front of titles. Two-letter tags
# that are also common title acronyms are deliberately not listed.
KNOWN_TAGS = frozenset({
    "MM", "CF", "TG", "MCHD", "TIF", "PFM", "DFBC", "MLM", "GKL",
    "KMH", "IMC", "OMKV", "YDF", "MZM", "KC",
})
_LANGUAGES = r"(?:tamil|malayalam|telugu|hindi|kannada|english)"
# Words in front of a title that announce an upload, optionally followed
# by the language of the release ("Hotstar Tamil", "New Release Malayalam").
_ANNOUNCE_RE = re.compile(
    r"#?(?:new[\s._\-]*releases?|latest[\s._\-]*releases?"
    r"|(?:jio|disney[\s._+\-]*)?hotstar)"
    rf"(?:{_SEP}{_LANGUAGES})?(?={_SEP}|$)",
    re.IGNORECASE,
)
_HANDLE_RE = re.compile(r"(?:@[A-Za-z0-9_]+|(?:https?://|www\.|t\.me/)\S+)")
_GROUP_RE = re.compile(r"[\[({][^\[\](){}]{1,40}[\])}]")
_TAG_RE = re.compile(r"([A-Z]{2,8})(?=" + _SEP + ")")
_LEAD_SEP_RE = re.compile(r"^[\s._\-–—|:+#~]+")
_WORD_RE = re.compile(r"[^\W_]+")
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
_PLAIN_FILLER_RE = re.compile(
    r"\d{3,4}p|mkv|mp4|avi|x26[45]|h26[45]|hevc|web|dl|rip|hdrip|webrip|bluray|" + _LANGUAGES,
    re.IGNORECASE,
)
MAX_PREFIXES = 3


def _default_is_filler(token: str) -> bool:
    return bool(_PLAIN_FILLER_RE.fullmatch(token))


def _has_title_text(rest: str, is_filler) -> bool:
    """True when ``rest`` still holds a word that is not a year or metadata."""
    for token in _WORD_RE.findall(rest):
        if _YEAR_RE.fullmatch(token) or _default_is_filler(token) or is_filler(token):
            continue
        return True
    return False


def _one_prefix(text: str):
    """Length of one junk prefix at the start of ``text`` (0 when none)."""
    for pattern in (_HANDLE_RE, _GROUP_RE, _ANNOUNCE_RE):
        match = pattern.match(text)
        if match:
            return match.end()
    match = _TAG_RE.match(text)
    if match and match.group(1) in KNOWN_TAGS:
        return match.end()
    return 0


def strip_title_prefix(name: str, is_filler=None) -> str:
    """``name`` without leading uploader/channel junk, for title parsing.

    ``is_filler(token)`` says whether a word is release metadata (language,
    quality, codec); a prefix is only removed when a word that is neither
    metadata nor a year remains after it. Returns ``name`` unchanged when
    nothing safe can be removed.
    """
    original = text = str(name or "")
    is_filler = is_filler or _default_is_filler  # the defaults always apply too
    changed = False
    for _ in range(MAX_PREFIXES):
        body = _LEAD_SEP_RE.sub("", text)
        cut = _one_prefix(body)
        if not cut:
            break
        rest = _LEAD_SEP_RE.sub("", body[cut:])
        if not _has_title_text(rest, is_filler):
            break
        text, changed = rest, True
    return text if changed else original
