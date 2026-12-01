"""User-facing strings and the Unicode "fancy font" helper (Zev Movies style).

Plain data and small functions: no I/O, no config reads (the brand name comes
from the BOT_NAME environment variable once, at import). Every function that
returns message text targets Telegram HTML parse mode and escapes user values.
Fancy fonts are for headers, labels and buttons only; file names stay plain.
"""

import html
import os
import re
import unicodedata

BRAND = os.getenv("BOT_NAME", "").strip() or "Zev Movies"


def contact_url(value: str) -> str:
    """A @username or a full link, as a button URL."""
    return value if value.startswith("http") else "https://t.me/" + value.lstrip("@")


# Change it in your .env so people reach you and not the author.
CONTACT_URL = contact_url(os.getenv("CONTACT_LINK", "").strip() or "https://t.me/meencurry")

# ── Fancy fonts ───────────────────────────────────────────────────────────
_BOLD_UPPER, _BOLD_LOWER, _BOLD_DIGIT = 0x1D5D4, 0x1D5EE, 0x1D7EC
_ITALIC_UPPER, _ITALIC_LOWER = 0x1D608, 0x1D622
_SMALL_CAPS = dict(zip("abcdefghijklmnopqrstuvwxyz", "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ"))

# Tags and entities are passed through untouched so the helpers are safe on HTML.
_MARKUP = re.compile(r"(<[^>]*>|&#?\w+;)")


def _map_bold(ch: str) -> str:
    if "A" <= ch <= "Z":
        return chr(_BOLD_UPPER + ord(ch) - 65)
    if "a" <= ch <= "z":
        return chr(_BOLD_LOWER + ord(ch) - 97)
    if "0" <= ch <= "9":
        return chr(_BOLD_DIGIT + ord(ch) - 48)
    return ch


def _map_italic(ch: str) -> str:
    if "A" <= ch <= "Z":
        return chr(_ITALIC_UPPER + ord(ch) - 65)
    if "a" <= ch <= "z":
        return chr(_ITALIC_LOWER + ord(ch) - 97)
    return ch


def _map_small_caps(ch: str) -> str:
    return _SMALL_CAPS.get(ch.lower(), ch)


def _convert(text, mapper) -> str:
    parts = _MARKUP.split(str(text))
    return "".join(p if i % 2 else "".join(mapper(c) for c in p) for i, p in enumerate(parts))


def bold(s) -> str:
    """Sans-serif bold: 'Movie Hub' -> 𝗠𝗼𝘃𝗶𝗲 𝗛𝘂𝗯. Non-letters pass through."""
    return _convert(s, _map_bold)


def _map_sans(ch: str) -> str:
    if "A" <= ch <= "Z":
        return chr(0x1D5A0 + ord(ch) - 65)
    if "a" <= ch <= "z":
        return chr(0x1D5BA + ord(ch) - 97)
    if "0" <= ch <= "9":
        return chr(0x1D7E2 + ord(ch) - 48)
    return ch


def sans(s) -> str:
    """Light sans-serif letters for body lines: 'Files ready' -> 𝖥𝗂𝗅𝖾𝗌 𝗋𝖾𝖺𝖽𝗒."""
    return _convert(s, _map_sans)


def italic(s) -> str:
    """Sans-serif italic letters (digits unchanged)."""
    return _convert(s, _map_italic)


def small_caps(s) -> str:
    """Small capitals: 'Movie' -> ᴍᴏᴠɪᴇ."""
    return _convert(s, _map_small_caps)


def _e(value) -> str:
    return html.escape(str(value or ""), quote=False)


# ── Start screen ──────────────────────────────────────────────────────────
START_PROMPT = "Send me a movie or series name"


RULE = "━━━━━━━━━━━━━━"


def card(title, lines, footer=None) -> str:
    """The one fixed message template: ``<emoji> <b>Title</b>``, a rule, the
    emoji-led ``lines``, then (optional) a rule and ``footer``.

    ``title`` starts with its emoji ("🔒 Join to get your file"); its words
    get the bold font. Lines and footer are HTML the caller already escaped."""
    title = str(title)
    icon, _, rest = title.partition(" ")
    if not (rest and icon and unicodedata.category(icon[0]) == "So"):
        icon, rest = "", title
    head = f"<b>{bold(rest)}</b>"
    parts = [f"{icon} {head}" if icon else head, RULE, *[line for line in lines if line]]
    if footer:
        parts += [RULE, footer]
    return "\n".join(parts)

BOX_TOP = "╭───────────────⭓"
BOX_BOTTOM = "╰───────────────⭓"
START_RULE = "━━━━━━━━━━━━━━━━━━"

# Welcome layout: bold greeting + tagline, a box of short feature lines
# in light sans, one tip, a rule and a footer. Malayalam lines stay plain
# (Unicode font styles only exist for Latin letters).
_START_LINES = {
    "en": {
        "greeting": "Welcome",
        "tagline": f"{BRAND} — Your Movie & Series Finder",
        "features": (
            ("🔎", "Instant movie & series search"),
            ("🌐", "Malayalam · Tamil · Hindi · English"),
            ("📥", "Files delivered right here"),
        ),
        "ready": "files ready",
        "tip": "💡 Send a name with the year, like <code>Leo 2023</code>",
        "footer": "🚀 Powered by",
    },
    "ml": {
        "greeting": "Welcome",
        "tagline": f"{BRAND} — Your Movie & Series Finder",
        "features": (
            ("🔎", "സിനിമകളും സീരീസുകളും ഉടനടി തിരയാം"),
            ("🌐", "മലയാളം · തമിഴ് · ഹിന്ദി · ഇംഗ്ലീഷ്"),
            ("📥", "ഫയലുകൾ ഇവിടെത്തന്നെ ലഭിക്കും"),
        ),
        "ready": "ഫയലുകൾ റെഡി",
        "tip": "💡 പേരും വർഷവും അയയ്ക്കൂ: <code>Leo 2023</code>",
        "footer": "🚀 Powered by",
    },
}


def start_text(first_name: str = "", total_files=0, lang: str = "en") -> str:
    """Home-screen caption (under the banner)."""
    s = _START_LINES.get(lang, _START_LINES["en"])
    name = _e(first_name) or "there"
    try:
        total = f"{int(total_files or 0):,}"
    except (TypeError, ValueError):
        total = _e(total_files)

    def light(text):
        # Latin text gets the light sans font; Malayalam stays as typed.
        return sans(text) if lang == "en" else text

    features = [f"{emoji} {light(text)}" for emoji, text in s["features"]]
    features.append(f"📚 {sans(total)} {light(s['ready'])}")
    return "\n".join(
        [
            f"🌟 <b>{bold(s['greeting'])} {name},</b>",
            f"🎬 <b>{bold(s['tagline'])}</b>",
            "",
            BOX_TOP,
            *features,
            BOX_BOTTOM,
            "",
            s["tip"],
            START_RULE,
            f"{s['footer']} <b>{bold(BRAND)}</b>",
        ]
    )


# Button labels (fancy style). BACK / NEXT stay plain words: they sit on
# the page row beside file buttons, which never use fancy fonts.
BACK = "◀ Back"
NEXT = "Next ▶"
BTN_SEND_ALL = "📦 Send all episodes"
FILTER_ALL = "All"
FILTER_ANY = "Any"
SELECTED_MARK = "✓ "
DOWNLOAD_NOW = "🎬 DOWNLOAD NOW 🔥"
BTN_SEARCH_GUIDE = "🔎 How to search"
BTN_REQUEST_GROUP = "💬 Request group"
BTN_CONTACT = "✉️ Contact"
BTN_NEW_RELEASES = "📢 New releases"
BTN_MOVIE_HUB = f"🎬 {BRAND}"
BTN_ADD_TO_GROUP = "➕ Add me to your group"
BTN_BACK_HOME = "⌂ Back to home"
BTN_GET_FILE = "📥 GET FILE"
BTN_REQUEST_JOIN = "📢 Request to join channel"
BTN_TRY_AGAIN = "🔄 Try again"


# ── Results ───────────────────────────────────────────────────────────────
def results_caption(
    query, first_name, total: int, page: int, total_pages: int, more: bool = False, shown: int | None = None
) -> str:
    """Results header. `page` is 1-based; `more` shows a capped total as "1000+";
    `shown` (when fewer than `total`) says how many files the pages list."""
    plus = "+" if more else ""
    showing = f" ({bold('showing')} {shown:,})" if shown is not None and shown < total else ""
    return (
        f"🔍 <b>{bold('Results Found For')}</b> <code>{_e(query)}</code>\n"
        f"🗣 <b>:</b> {_e(first_name)}\n"
        f"#⃣ <b>{bold('Files')}:</b> {total:,}{plus}{showing} - 📚 <b>{bold('Page')}:</b> {page}/{total_pages}"
    )


def page_label(page: int, total_pages: int) -> str:
    """Middle page-row button, 1-based: ``2 / 9``."""
    return f"{page} / {total_pages}"


# ── Toasts (short callback answers) ───────────────────────────────────────
TOAST_SENDING_FILE = "📥 Getting your file…"
TOAST_CHECKING = "Checking…"


def page_toast(page: int, total_pages=None) -> str:
    """1-based: ``Page 2 of 9`` (``Page 2`` when an old button lacks the total)."""
    return f"Page {page} of {total_pages}" if total_pages else f"Page {page}"


def filter_toast(kind: str, value=None) -> str:
    """``kind`` "l" (language) or "q" (quality); ``value`` None means "all"."""
    if kind == "l":
        return f"Filter: {value}" if value else "All languages"
    return f"Quality: {value}" if value else "All qualities"


def send_all_toast(count=None) -> str:
    return f"📦 Getting {count} episodes…" if count else "📦 Getting your episodes…"


def _files_line(count: int, page: int, total_pages: int, more=False, shown=None, filter_note="") -> str:
    plus = "+" if more else ""
    showing = f" (showing {shown:,})" if shown is not None and shown < count else ""
    note = f" · {_e(filter_note)}" if filter_note else ""
    return f"📁 <b>{count:,}{plus}</b> files{showing}{note} · page {page} of {total_pages}"


def _runtime(minutes) -> str:
    try:
        minutes = int(minutes or 0)
    except (TypeError, ValueError):
        return ""
    if minutes <= 0:
        return ""
    hours, rest = divmod(minutes, 60)
    return f"{hours}h {rest:02d}m" if hours else f"{rest}m"


def results_card_text(card: dict, count: int, page: int, total_pages: int, more=False, shown=None, filter_note="") -> str:
    """DM info card (TMDB-verified title): title (year), rating/genre/runtime, counts.

    ``page`` is 1-based. Only called when the TMDB match is certain."""
    title = f"🎬 <b>{bold(_e(card.get('title')))}</b>"
    if card.get("year"):
        title += f" ({_e(card['year'])})"
    meta = []
    rating = float(card.get("rating") or 0)
    if rating > 0:
        meta.append(f"TMDB {rating:.1f}")
    genres = [g for g in card.get("genres") or [] if g]
    if genres:
        meta.append(_e(genres[0]))
    runtime = _runtime(card.get("runtime"))
    if runtime:
        meta.append(runtime)
    lines = [title]
    if meta:
        lines.append("⭐ " + " · ".join(meta))
    lines.append(_files_line(count, page, total_pages, more, shown, filter_note))
    return "\n".join(lines)


def results_header_text(query, count: int, page: int, total_pages: int, more=False, shown=None, filter_note="") -> str:
    """DM text header in the card's style, used when no certain TMDB match exists."""
    return (
        f"🔍 <b>{bold('Results for')}</b> <code>{_e(query)}</code>\n"
        + _files_line(count, page, total_pages, more, shown, filter_note)
    )


def sending_episodes_text(count: int, minutes) -> str:
    """Short note before a season batch; one warning instead of one per file."""
    return (
        f"📦 <b>{bold('Sending')} {count} {bold('episodes')}…</b>\n"
        f"They will be deleted in <b>{minutes} minutes</b>. "
        "Forward them to your Saved Messages to keep them."
    )


def no_results_text(query, lang: str = "en") -> str:
    """Spelling guide shown when nothing matches: bilingual (Malayalam +
    English) by default; ``lang="ml"`` is the short Malayalam-only notice."""
    if lang == "ml":
        # The query stays out of the title: card() bolds title letters.
        return card(
            "🔎 ഫലങ്ങളൊന്നും ലഭിച്ചില്ല",
            [
                f"🔍 <code>{_e(query)}</code>",
                "💬 ഇത് ഇതുവരെ അപ്‌ലോഡ് ചെയ്തിട്ടില്ലായിരിക്കാം, അല്ലെങ്കിൽ അക്ഷരത്തെറ്റ് ഉണ്ടാകാം.",
            ],
        )
    return card(
        "❌ No Results",
        [
            f"🔍 <code>{_e(query)}</code>",
            "💬 ഈ പേരിൽ ഫയൽ കണ്ടെത്താനായില്ല. സ്പെല്ലിംഗ് ഒന്ന് കൂടി നോക്കൂ.",
            "💬 We could not find this title. Please check the spelling.",
            f"💡 <b>{bold('How to search')}</b>",
            "🔤 ഇംഗ്ലീഷിൽ മാത്രം ടൈപ്പ് ചെയ്യുക / Type in English only",
            "🚫 ചിഹ്നങ്ങൾ വേണ്ട / No symbols",
            "🎬 സിനിമയുടെ പേരും വർഷവും മാത്രം / Movie name and year only",
            "✅ <code>Lost S01E01</code>",
            "✅ <code>SpiderMan No Way Home</code>",
            "❌ <code>lost season 1 episode 1 hd download!!</code>",
            "❌ <code>spider-man: no way home (2021) tamil dubbed</code>",
        ],
    )


def search_guide_text(lang: str = "en") -> str:
    """Search Guide (help) screen: steps and spelling examples (EN is bilingual)."""
    if lang == "ml":
        return card(
            "🔎 How to find your movie",
            [
                "1️⃣ സിനിമ/സീരീസ് പേര് ടൈപ്പ് ചെയ്യുക",
                "2️⃣ വേണ്ട ഫയൽ ടാപ്പ് ചെയ്യുക",
                "3️⃣ ഇത് ഉടൻ നിങ്ങളുടെ PM-ൽ ലഭിക്കും",
                "⚡ <b>Power search</b>: Try <code>Leo Malayalam 1080p</code> to narrow results instantly.",
            ],
            "💬 <i>കിട്ടിയില്ലേ? Request ബട്ടൺ ഉപയോഗിക്കൂ — 24 മണിക്കൂറിനുള്ളിൽ അപ്‌ലോഡ് ചെയ്യാം.</i>",
        )
    return card(
        "🔎 How to search",
        [
            "1️⃣ സിനിമ/സീരീസ് പേര് ടൈപ്പ് ചെയ്യുക / Type a movie or series name",
            "2️⃣ വേണ്ട ഫയൽ ടാപ്പ് ചെയ്യുക / Tap the file you want",
            "3️⃣ ഫയൽ ഈ ചാറ്റിൽ ലഭിക്കും / It arrives in this chat",
            "✅ <code>Leo 2023</code>",
            "✅ <code>Lost S01E01</code>",
            "❌ <code>leo full movie hd download!!</code>",
        ],
        "💬 <i>Not found? Use the Request button and we will add it.</i>",
    )


# ── Files ─────────────────────────────────────────────────────────────────
def file_caption(file_name, audio=None) -> str:
    """Caption under a delivered file. File name stays plain."""
    text = f"📁 <code>{_e(file_name)}</code>"
    if audio:
        text += f"\n🔊 <b>{bold('Audio')}:</b> {_e(audio)}"
    return text


def delete_warning(minutes, protected=False) -> str:
    """Bilingual auto-delete warning in the start message's box style."""
    return "\n".join(
        [
            f"╭───⭓ ⏳ <b>{bold('AUTO-DELETE')}</b>",
            f"│ {sans('Gone in')} <b>{bold(f'{minutes} min')}</b>",
            f"│ {minutes} മിനിറ്റിൽ ഡിലീറ്റ് ആകും",
            f"╰───⭓ 📌 {sans('Watch it before then' if protected else 'Save it: forward to Saved Messages')}",
        ]
    )


def file_deleted_text() -> str:
    """Shown after the timer; the caller adds the GET FILE link button."""
    return card(
        "🗑 Your requested file has been deleted!",
        ["📥 Tap <b>GET FILE</b> below to receive it again."],
    )


def request_expired_text() -> str:
    """Shown when an old results button is pressed."""
    return card(
        "⌛ Request expired",
        ["🔁 This button is too old. Please send the movie name again."],
    )


def request_sent_text(movie_name) -> str:
    """Confirmation after a /request or Request button reaches the admins."""
    return card(
        "✅ Request sent",
        [
            f"🎬 Your request for <b>{_e(movie_name)}</b> has been sent to the admins",
            "🔔 We'll notify you here once it's uploaded.",
        ],
    )


def force_join_text() -> str:
    """Prompt asking the user to request to join before receiving the file."""
    return card(
        "🔒 Join to get your file",
        [
            "👇 Click the button below and press <b>Request to Join</b>.",
            "📥 Your file will be sent right after.",
        ],
    )


def join_then_try_again_text() -> str:
    """Prompt when some missing channels are not request-to-join gates."""
    return card(
        "🔒 Join to get your file",
        ["👇 Join every channel below (press <b>Request to Join</b> where shown), then tap <b>Try Again</b>."],
    )


def join_channels_text(count: int, still: bool = False) -> str:
    """Prompt for plain (not request-to-join) channels; the buttons list them."""
    heading = (
        f"Still missing {count} channel(s)"
        if still
        else f"Almost there — join {count} channel(s) to unlock this file"
    )
    return card(f"🔐 {heading}", ["👇 Tap each one below, then hit <b>✅ Continue</b>."])


def join_request_not_found_text() -> str:
    """Try Again found no recorded join request: re-request to send a new one."""
    return card(
        "🔒 Join request not found",
        [
            "💬 നിങ്ങളുടെ ജോയിൻ റിക്വസ്റ്റ് ഞങ്ങൾക്ക് കിട്ടിയില്ല. ചാനലിൽ പോയി പഴയ റിക്വസ്റ്റ് "
            "ക്യാൻസൽ ചെയ്ത്, വീണ്ടും <b>Request to Join</b> അമർത്തുക.",
            "💬 We did not receive your join request. Open the channel, cancel your "
            "pending request, then press <b>Request to Join</b> again.",
            "🔄 Then tap <b>Try Again</b> if the file does not arrive.",
        ],
    )


# ── Posters ───────────────────────────────────────────────────────────────
CAPTION_LIMIT = 1024
_QUALITY_ORDER = ("4K", "2160p", "1080p", "720p", "480p", "360p")


def tg_len(text) -> int:
    """Length as Telegram counts it (UTF-16 code units: fancy letters/emoji are 2)."""
    return len(str(text).encode("utf-16-le")) // 2


def _names(values) -> list:
    if isinstance(values, str):
        values = values.split(",")
    return [str(v).strip() for v in values or () if str(v).strip()]


def _hashtag(value) -> str:
    tag = re.sub(r"\W", "", str(value))
    return f"#{tag}" if tag and not tag.isdigit() else ""


def _trim_text(text: str, budget: int) -> str:
    """Escaped ``text`` cut at a word so it fits ``budget`` Telegram units."""
    if tg_len(_e(text)) <= budget:
        return _e(text)
    raw = text[:budget]
    while raw and tg_len(_e(raw.rstrip(" ,.;:")) + "…") > budget:
        cut = raw.rsplit(" ", 1)[0]
        raw = cut if cut != raw else raw[:-1]
    return _e(raw.rstrip(" ,.;:")) + "…" if raw.strip() else ""


def poster_caption(
    title, year=None, languages=None, *, season=None, rating=None, rating_source=None, genres=None,
    qualities=None, overview=None
) -> str:
    """New-release post caption (<= 1024 Telegram units). Lines whose data is
    missing are left out; the overview is trimmed to fit."""
    head = f"{title}" + (f" · Season {season}" if season is not None else f" ({year})" if year else "")
    title_line = f"🎬 <b>{bold(_e(head))}</b>"
    genres, languages = _names(genres), _names(languages)
    qualities = sorted(
        _names(qualities),
        key=lambda q: _QUALITY_ORDER.index(q) if q in _QUALITY_ORDER else len(_QUALITY_ORDER),
    )
    try:
        rating = float(rating or 0)
    except (TypeError, ValueError):
        rating = 0
    meta = ([f"⭐ {_e(rating_source or 'TMDB')} {rating:.1f}"] if rating > 0 else []) + (
        [f"🎭 {_e(', '.join(genres[:3]))}"] if genres else []
    )
    info = [" · ".join(meta)] if meta else []
    if languages:
        info.append(f"🔊 Languages: {_e(', '.join(languages))}")
    if qualities:
        info.append(f"💿 Qualities: {_e(' · '.join(qualities))}")
    tags = " ".join(t for t in dict.fromkeys(_hashtag(v) for v in genres[:3] + languages) if t)

    def build(story: str) -> str:
        parts = [title_line]
        if info:
            parts += [RULE, *info]
        if story:
            parts += [RULE, f"<blockquote expandable>📖 {story}</blockquote>"]
        if tags:
            parts.append(tags)
        return "\n".join(parts)

    story = str(overview or "").strip()
    if story:
        budget = CAPTION_LIMIT - tg_len(build("x")) + 1
        story = _trim_text(story, budget) if budget >= 20 else ""
    return build(story)


def poster_slug(title, year=None, language=None, limit=57) -> str:
    """Deep-link search slug: title_year_language, [a-z0-9_] only, <= limit.

    /start decodes it by turning "_" back into spaces, so words are joined
    with single underscores. Telegram caps start payloads at 64 chars:
    "search_" (7) + 57 = 64.
    """
    text = " ".join(str(part) for part in (title, year, language) if part)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    slug = "_".join(re.findall(r"[a-z0-9]+", text))
    if len(slug) > limit:
        slug = slug[:limit] if slug[limit] == "_" else slug[:limit].rsplit("_", 1)[0][:limit]
    return slug.strip("_")


def poster_search_url(bot_username, title, year=None, language=None) -> str:
    return f"https://t.me/{bot_username}?start=search_{poster_slug(title, year, language)}"


def poster_button_url(bot_username, release_key, title, year=None, language=None, season=None) -> str:
    """DOWNLOAD NOW link: a title search for movies; the exact release file
    list (release_<key>) for series, whose SxxEyy files lack the words
    "season N", and whenever the title gives no Latin-letter slug."""
    if season is None and re.search(r"[a-z]", poster_slug(title, year, language)):
        return poster_search_url(bot_username, title, year, language)
    return f"https://t.me/{bot_username}?start=release_{release_key}"
