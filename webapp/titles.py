"""Title clean-up and grouping for the mini app only.

The bot's DM labels keep using ``plugins.filter._display_title`` unchanged;
this module only refines its result for mini app tiles:

* always: drop emoji/punctuation-only tokens, a stray lowercase leading
  letter (``l Bethlehem ...``; not "a"/"i") and trailing edition words
  (IMAX, Extended, Remastered, Proper, Uncut, Full Movie, ...);
* only when the shorter title is already in the same result set (same kind
  and year): leading uploader tags (short ALL-CAPS tokens such as PM, CF,
  TIF HW, or "Title"), trailing filler/metadata words ("Movie", "Film",
  "Hindi", "1080p", "Tam", ...) and a trailing "Part/Parte N" (parts also
  need a year; two part numbers of one title and year count too).
  Sequels such as "KGF Chapter 2" or "Drishyam 2" are never shortened;
* split titles (same kind): "X Chapter/Ch/Vol 1" and the bare "X" of the
  same year are one title (keyed by the bare name, shown with the suffix);
  a yearless copy joins the dated title with the same name when there is
  exactly one such year (remakes keep yearless copies apart);
* display: "Don t" -> "Don't", "Dog s" -> "Dog's" (stored names have the
  apostrophe replaced by a space).
"""

import re
from collections import Counter, defaultdict

from plugins.filter import _is_metadata_word  # read-only reuse of the bot's metadata words

_WORD_RE = re.compile(r"\w+")
_NON_WORD_RE = re.compile(r"[^\w]+")
_TAG_RE = re.compile(r"[A-Z]{1,6}")
_SIZE_RE = re.compile(r"\d+(?:\.\d+)?(?:m|mb|g|gb)", re.IGNORECASE)
_LEADING_JUNK = {"title", "movies"}
_PART_WORDS = {"part", "parte", "pt", "partie"}
_PART_FUSED_RE = re.compile(r"(?:part|parte|pt)([1-9])", re.IGNORECASE)
# "Chapter 1"/"Ch 1"/"Vol 1" (casefolded key words): the first film of a
# numbered series, the same film as its bare name. Higher numbers are sequels.
_FIRST_WORDS = {"chapter", "chap", "ch", "vol", "volume"}
_FIRST_FUSED_RE = re.compile(r"(?:chapter|chap|ch|vol|volume)0?1")
# Short site tags in lenticular/full-width brackets ("【CP】"), which the
# bot's display title keeps.
_WIDE_TAG_RE = re.compile(r"[【〔［][^】〕］]{0,24}[】〕］]")
MAX_LEADING_TAGS = 3
# Uploader/channel tags seen in front of titles in the live index (exact
# upper case), always dropped. Ambiguous ones (DC, MC, CC, BO, TC, MP, SI)
# are only dropped by the conditional rule in merge_variants.
KNOWN_TAGS = {
    "PM", "CF", "MCHD", "TIF", "HW", "TG", "PFM", "DFBC", "MLM", "MM", "GKL", "KC",
    "MW", "FT", "KMH", "IMC", "OMKV", "CB", "CG", "CT", "KR", "YM", "YDF", "MZM",
    "MASHOBUC",
}

# Trailing words that never belong to a film's title (casefolded phrases).
_EDITION_TAIL = (
    ("full", "movie"),
    ("directors", "cut"),
    ("director", "s", "cut"),
    ("extended", "cut"),
    ("extended", "edition"),
    ("imax", "edition"),
    ("special", "edition"),
    ("imax",),
    ("extended",),
    ("remastered",),
    ("proper",),
    ("uncut",),
    ("unrated",),
    ("repack",),
)
# Trailing words dropped only when the shorter title exists ("Scary Movie"
# stays); the bot's language/quality/codec words count as well.
_FILLER_TAIL = {
    "movie", "film", "full", "dubb", "dubbed", "multiaudio",
    "tam", "mal", "tel", "hin", "kan", "eng",
}

_NEGATIONS = {
    "don", "can", "won", "isn", "aren", "wasn", "weren", "didn", "doesn", "couldn",
    "wouldn", "shouldn", "haven", "hasn", "hadn", "ain", "mustn", "needn", "shan",
}
_CONTRACTION_STEMS = {
    "m": {"i"},
    "re": {"you", "we", "they", "who", "what"},
    "ll": {"i", "you", "he", "she", "we", "they", "it", "that"},
    "ve": {"i", "you", "we", "they", "could", "would", "should", "might", "must"},
    "d": {"i", "you", "he", "she", "we", "they"},
}


def tidy_tokens(title):
    """Unconditional clean-up of a ``_display_title`` result; a token list."""
    text = _WIDE_TAG_RE.sub(" ", str(title or ""))  # "【CP】Chithram" -> "Chithram"
    if not _WORD_RE.search(text):
        text = str(title or "")
    tokens = [t for t in text.split() if _WORD_RE.search(t)]
    for _ in range(MAX_LEADING_TAGS):
        if len(tokens) > 1 and _compact(tokens[0]) in KNOWN_TAGS:
            tokens = tokens[1:]
    if len(tokens) > 1 and len(tokens[0]) == 1 and tokens[0].isalpha() and tokens[0].islower() \
            and tokens[0] not in ("a", "i"):
        tokens = tokens[1:]
    stripped = True
    while stripped:
        stripped = False
        low = [t.casefold() for t in tokens]
        for phrase in _EDITION_TAIL:
            if len(tokens) > len(phrase) and tuple(low[-len(phrase):]) == phrase:
                tokens = tokens[: -len(phrase)]
                stripped = True
                break
    return tokens


def key_words(tokens):
    """Casefolded word tuple used in the grouping key (and the title search)."""
    return tuple(_WORD_RE.findall(" ".join(tokens).casefold()))


def display_title(tokens):
    """Tokens joined for display, with split contractions rejoined."""
    out = []
    for index, token in enumerate(tokens):
        prev = out[-1] if out else ""
        low, prev_low = token.casefold(), prev.casefold()
        joined = False
        if prev.isalpha():
            if low == "t" and prev_low in _NEGATIONS:
                joined = True
            elif low == "s" and len(prev) >= 2 and (token == "s" or index < len(tokens) - 1):
                joined = True
            elif prev_low in _CONTRACTION_STEMS.get(low, ()):
                joined = True
        if joined:
            out[-1] = f"{prev}'{token}"
        else:
            out.append(token)
    return " ".join(out)


def _part_split(tokens):
    """``(base_tokens, part_number)`` when the title ends in "Part N", else None."""
    if len(tokens) >= 3 and tokens[-2].casefold() in _PART_WORDS and tokens[-1] in "123456789" \
            and len(tokens[-1]) == 1:
        return tokens[:-2], tokens[-1]
    if len(tokens) >= 2:
        fused = _PART_FUSED_RE.fullmatch(tokens[-1])
        if fused:
            return tokens[:-1], fused.group(1)
    return None


def _is_tail_junk(token):
    compact = _compact(token)
    return (
        compact.casefold() in _FILLER_TAIL
        or bool(_SIZE_RE.fullmatch(compact))
        or (bool(compact) and _is_metadata_word(compact))
    )


def _tail_variants(tokens, year):
    """The title itself, then shorter and shorter conditional reductions
    (trailing filler/metadata words one at a time, a trailing "Part N")."""
    variants = [tokens]
    current = tokens
    while len(current) > 1:
        part = _part_split(current)
        if part and year and part[0]:
            current = part[0]
        elif _is_tail_junk(current[-1]) or (year and current[-1] == year):
            current = current[:-1]
        else:
            break
        variants.append(current)
    return variants


def merge_variants(entries):
    """Set each entry's grouping ``key`` and display ``title``.

    Every entry needs ``tokens`` (from :func:`tidy_tokens`), ``year`` and
    ``kind``. ``own_key`` is the key before any variant merge, so a key
    produced elsewhere (a smaller result set) can still be found.
    """
    def _key(kind, words, year):
        return f"{kind[0]}:{' '.join(words)}|{year}"

    anchors = set()
    parts = defaultdict(set)
    for entry in entries:
        words = key_words(entry["tokens"])
        entry["own_key"] = _key(entry["kind"], words, entry["year"])
        anchors.add(entry["own_key"])
        part = _part_split(entry["tokens"])
        if part and entry["year"]:
            parts[_key(entry["kind"], key_words(part[0]), entry["year"])].add(part[1])
    anchors.update(key for key, numbers in parts.items() if len(numbers) > 1)

    redirect = {}  # own key -> (shorter key, its tokens); first reduction wins
    chosen = []
    for entry in entries:
        tokens, kind, year = entry["tokens"], entry["kind"], entry["year"]
        best = None
        for lead in range(0, MAX_LEADING_TAGS + 1):
            if lead and (len(tokens) <= lead or not _is_tag(tokens[lead - 1])):
                break
            for index, variant in enumerate(_tail_variants(tokens[lead:], year)):
                key = _key(kind, key_words(variant), year)
                if (lead or index) and key_words(variant) and key in anchors:
                    best = (key, variant)
                    break
            if best:
                break
        if best:
            redirect.setdefault(entry["own_key"], best)
        chosen.append(best or (entry["own_key"], tokens))

    words = []  # final key words per entry
    for entry, (key, tokens) in zip(entries, chosen):
        for _ in range(MAX_LEADING_TAGS + 2):  # "TIF HW X" -> "HW X" -> "X"
            hop = redirect.get(key)
            if hop is None or hop[0] == key:
                break
            key, tokens = hop
        entry["key"] = key
        entry["title"] = display_title(tokens)
        words.append(key_words(tokens))
    _merge_splits(entries, words, _key)
    return entries


def _first_base(words):
    """Key words without a trailing "Chapter/Ch/Vol 1", else None."""
    if len(words) >= 3 and words[-2] in _FIRST_WORDS and words[-1] in ("1", "01"):
        return words[:-2]
    if len(words) >= 2 and _FIRST_FUSED_RE.fullmatch(words[-1]):
        return words[:-1]
    return None


def _merge_splits(entries, words, make_key):
    """Join split titles after the variant merge (see the module notes)."""
    # "X Chapter 1" / "X Ch 1" / "X Vol 1" / "X", one kind and year -> key of X.
    clusters = defaultdict(set)
    for entry, own in zip(entries, words):
        if entry["year"]:
            target = make_key(entry["kind"], _first_base(own) or own, entry["year"])
            clusters[target].add(entry["key"])
    suffixed = defaultdict(Counter)  # merged key -> titles that carry the suffix
    for entry, own in zip(entries, words):
        if not entry["year"]:
            continue
        base = _first_base(own)
        target = make_key(entry["kind"], base or own, entry["year"])
        if len(clusters[target]) > 1:
            entry["key"] = target
            if base:
                suffixed[target][entry["title"]] += 1
    for entry in entries:
        if entry["key"] in suffixed:  # the full name ("KGF Chapter 1") finds the poster
            entry["title"] = suffixed[entry["key"]].most_common(1)[0][0]

    # A yearless copy joins the one dated title it names (same kind).
    dated = defaultdict(set)   # (kind, words) -> dated keys
    shown = defaultdict(Counter)
    years = {}
    for entry, own in zip(entries, words):
        if entry["year"]:
            dated[(entry["kind"], own)].add(entry["key"])
            shown[entry["key"]][entry["title"]] += 1
            years[entry["key"]] = entry["year"]
    for entry, own in zip(entries, words):
        if entry["year"]:
            continue
        keys = dated.get((entry["kind"], own), ())
        if len(keys) == 1:
            (key,) = keys
            entry["key"], entry["year"] = key, years[key]
            entry["title"] = shown[key].most_common(1)[0][0]


def _compact(token):
    return _NON_WORD_RE.sub("", token)


def _is_tag(token):
    compact = _compact(token)
    if compact.casefold() in _LEADING_JUNK:
        return True
    return bool(_TAG_RE.fullmatch(compact)) and compact not in ("A", "I")
