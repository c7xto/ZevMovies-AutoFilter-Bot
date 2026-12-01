import os
import io
import re
import json
import asyncio
import logging
from dotenv import load_dotenv
from pyrogram import ContinuePropagation, StopPropagation
from pyrogram import Client, filters
from pyrogram.enums import ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import Message, InlineKeyboardButton, CallbackQuery
from plugins.mobile_ui import MobileInlineKeyboardMarkup as InlineKeyboardMarkup
from database.db import db, validate_config_restore
from database.shard_router import CAPACITY_LIMIT_MB
from database.local_state import local_state
from plugins.state import (
    clear_state as _clear_state_fn,
    get_state as _get_state_fn,
    set_state as _set_state_fn,
)
from plugins.verification_channels import (
    ChannelConfigurationError,
    VerifiedChannel,
    parse_request_fsub_input,
    resolve_request_fsub_channel,
)
from plugins.callbacks import answer_callback_safely
from plugins.access_gates import (
    CANONICAL_SCHEMA_VERSION,
    access_gate_health,
    add_gate,
    editable_gates,
    get_access_gates,
    new_gate,
    remove_gate,
    set_gate_interval,
    toggle_gate_mode,
)
from plugins.admin_ui import (
    CHANNELS,
    GATES,
    GROUPS,
    LIBRARY,
    LOOK,
    ROOT,
    SYSTEM,
    back_btn,
    btn,
    drop_picker,
    edit_prompt,
    nav,
    open_prompt,
    remove_input,
    screen,
    send_picker,
)
from plugins.ui_helpers import restore_prompt
from plugins.workload import workload_snapshot
from plugins.ui_text import BRAND
from utils import (
    ADMIN_ID,
    _no_preview,
    HELP_STEPS_EN,
    HELP_FOOTER_EN,
    _html,
    report_internal_error,
)

# load_dotenv() here so ADMIN_ID is populated before module-level filter decorators run
load_dotenv()

logger = logging.getLogger(__name__)
MAX_CONFIG_BACKUP_BYTES = 64 * 1024
CONFIG_RESTORE_CONFIRM_SECONDS = 120
HTML = ParseMode.HTML

_BACK_BTN = screen([], back=ROOT)


async def _get_state(admin_id):
    return await _get_state_fn(admin_id)


async def _set_state(admin_id, state):
    await _set_state_fn(admin_id, state)


async def _clear_state(admin_id):
    await _clear_state_fn(admin_id)


def _parse_config_backup(raw: bytes) -> dict:
    parsed = json.loads(raw)
    return validate_config_restore(parsed)


def _format_config_value(value, limit=72):
    rendered = json.dumps(value, ensure_ascii=False, default=str)
    return rendered if len(rendered) <= limit else f"{rendered[: limit - 3]}..."


def _format_restore_diff(current: dict, changes: dict) -> str:
    lines = ["Config restore preview", ""]
    for key in sorted(changes):
        lines.extend(
            [
                f"**{key}**",
                f"Before: `{_format_config_value(current.get(key))}`",
                f"After: `{_format_config_value(changes[key])}`",
                "",
            ]
        )
    lines.append("Apply these changes?")
    return "\n".join(lines)


async def _edit(callback, text, markup=None, parse_mode=HTML):
    """Second edit of an already answered tap (progress -> result)."""
    try:
        await callback.message.edit_text(text[:4096], reply_markup=markup, parse_mode=parse_mode)
    except MessageNotModified:
        pass


# ── CHANNEL ROLES ─────────────────────────────────────────────────────────────

ROLES = {
    "src": "📥 Sources",
    "rel": "📰 New Releases",
    "inbox": "🎫 Request Inbox",
    "log": "🛠 Log",
    "grp": "💬 Request group link",
    "main": "🎬 Main channel link",
}
CHANNEL_ROLES = ("src", "rel", "inbox", "log")
LINK_ROLES = ("grp", "main")
POST_ROLES = ("rel", "inbox", "log")
PICKER_IDS = {"src": 1, "rel": 2, "inbox": 3, "log": 4}
GATE_PICKER_ID = 5
_ROLE_HELP = {
    "src": "New files posted in these channels are indexed automatically. Needs: bot is admin.",
    "rel": "New uploads are announced here and the New Releases button opens it. "
    "Needs: bot is admin with Post Messages.",
    "inbox": "In-bot movie requests arrive here. Without it they go to the Log channel. "
    "Needs: bot is admin with Post Messages.",
    "log": "Optional. System alerts and request fallback. Needs: bot is admin with Post Messages.",
    "grp": "The Request group button on /start and under every file.",
    "main": "The main channel button under every delivered file.",
}
_ROLE_CONFIG_KEY = {"inbox": "request_channel_id", "log": "log_channel"}
_TME_LINK = re.compile(r"^https://t\.me/(?:\+[\w-]{8,}|joinchat/[\w-]{8,}|[A-Za-z][A-Za-z0-9_]{3,31})/?$")


def clean_tme_link(raw) -> str | None:
    """Return a normalised https://t.me/... link, or None if it is not one."""
    text = str(raw or "").strip()
    if text.casefold().startswith("t.me/"):
        text = "https://" + text
    if len(text) > 512 or not _TME_LINK.match(text):
        return None
    return text.rstrip("/")


def _source_ids(config):
    from plugins.live_library import source_ids

    return source_ids(config)


def _main_channel_link(config):
    return config.get("main_channel_link", os.getenv("MAIN_CHANNEL_LINK", "").strip())


def role_status(config: dict, role: str) -> tuple[str, str]:
    """(mark, short value) from config alone; Check does the live test."""
    if role == "src":
        ids = _source_ids(config)
        return ("✅", f"{len(ids)} channel(s)") if ids else ("⚠️", "None set")
    if role == "rel":
        channel_id = int(config.get("update_channel_id") or 0)
        link = config.get("update_channel")
        if channel_id and link:
            return "✅", str(channel_id)
        return "⚠️", "Incomplete" if channel_id or link else "Not set"
    if role == "inbox":
        if int(config.get("request_channel_id") or 0):
            return "✅", str(config["request_channel_id"])
        return ("⚪", "Uses Log") if config.get("log_channel") else ("⚠️", "Not set")
    if role == "log":
        value = config.get("log_channel")
        return ("✅", str(value)) if value not in (None, 0, "") else ("⚪", "Not set (optional)")
    link = config.get("main_group", "") if role == "grp" else _main_channel_link(config)
    if not link:
        return "⚪", "Not set"
    return ("✅", link) if clean_tme_link(link) else ("⚠️", "Invalid link")


def attention_items(config: dict) -> list[str]:
    items = [ROLES[role].split(" ", 1)[1] for role in ROLES if role_status(config, role)[0] == "⚠️"]
    bad_gates = sum(not access_gate_health(gate)[0] for gate in get_access_gates(config))
    if bad_gates:
        items.append(f"{bad_gates} access gate(s)")
    return items


async def check_channel(client, identifier, *, need_post=False, want_link=False, supplied_link=None):
    """Prove the target is a channel where the bot has the rights its role needs."""
    try:
        chat = await client.get_chat(identifier)
    except Exception as exc:
        raise ChannelConfigurationError(
            "I can't see that channel. Add the bot to it as an admin, then try again."
        ) from exc
    if getattr(chat, "type", None) != ChatType.CHANNEL:
        raise ChannelConfigurationError("That is not a channel. Pick a Telegram channel.")
    try:
        member = await client.get_chat_member(chat.id, client.me.id)
    except Exception as exc:
        raise ChannelConfigurationError(
            "I found the channel but can't check my rights there. Make the bot an admin."
        ) from exc
    if member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}:
        raise ChannelConfigurationError("The bot is not an admin in that channel yet.")
    privileges = getattr(member, "privileges", None)
    if need_post and member.status != ChatMemberStatus.OWNER and not getattr(
        privileges, "can_post_messages", False
    ):
        raise ChannelConfigurationError("The bot needs the Post Messages right in that channel.")
    username = getattr(chat, "username", None)
    link = f"https://t.me/{username}" if username else ""
    if want_link and not link:
        try:
            link = (await client.create_chat_invite_link(chat.id, creates_join_request=False)).invite_link
        except Exception:
            link = supplied_link or ""
        if not link:
            raise ChannelConfigurationError(
                "The channel is private and I could not make a join link. Give the bot the "
                "Invite Users right, or send: numeric ID + invite link."
            )
    return VerifiedChannel(chat_id=int(chat.id), link=link, title=str(chat.title or username or chat.id))


def channel_ref(message):
    """(identifier, private link) from a picked chat, a forward or pasted text."""
    shared = getattr(message, "chat_shared", None)
    if shared is not None and getattr(shared, "chat", None) is not None:
        return int(shared.chat.id), None
    origin = getattr(message, "forward_origin", None)
    forwarded = origin is not None or getattr(message, "forward_date", None) is not None
    chat = None
    if origin is not None:
        chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
    chat = chat or getattr(message, "forward_from_chat", None)
    if chat is not None:
        return int(chat.id), None
    if forwarded:
        raise ChannelConfigurationError("Forward a post from the channel itself.")
    return parse_request_fsub_input(message.text or "")


async def channels_view(note=""):
    config = await db.get_config()
    rows, lines = [], []
    for role in ROLES:
        mark, value = role_status(config, role)
        rows.append([btn(f"{mark} {ROLES[role]}", f"ad:ch:{role}")])
        lines.append(f"{mark} {ROLES[role]}: <code>{_html(value[:48])}</code>")
    rows.append([btn("🩺 Check all", "ad:ch:check")])
    text = (
        "📡 <b>Channels</b>\n\n"
        + "\n".join(lines)
        + "\n\n✅ ready · ⚠️ needs attention · ⚪ not set\nTap a row to set, change or check it."
    )
    return (note + "\n\n" if note else "") + text, screen(rows, back=ROOT)


async def role_view(role, note=""):
    config = await db.get_config()
    mark, value = role_status(config, role)
    if role == "src":
        return await sources_view(note)
    text = f"{ROLES[role]}\n\n{_ROLE_HELP[role]}\n\nNow: {mark} <code>{_html(value)}</code>"
    if role == "rel" and config.get("update_channel"):
        text += f"\nJoin link: <code>{_html(config['update_channel'])}</code>"
    stored = {
        "rel": config.get("update_channel_id") or config.get("update_channel"),
        "inbox": config.get("request_channel_id"),
        "log": config.get("log_channel"),
        "grp": config.get("main_group"),
        "main": config.get("main_channel_link"),
    }
    is_set = bool(stored[role])
    rows = [[btn("✏ Change" if is_set else "➕ Set", f"ad:ch:{role}:set")]]
    second = []
    if role in CHANNEL_ROLES and is_set:
        second.append(btn("🔍 Check", f"ad:ch:{role}:chk"))
    if is_set:
        second.append(btn("🗑 Clear", f"ad:ch:{role}:rm"))
    rows.append(second)
    if role == "rel":
        rows.append([btn("📡 Automatic Library", "live_status")])
    return (note + "\n\n" if note else "") + text, screen(rows, back=CHANNELS)


async def sources_view(note=""):
    config = await db.get_config()
    env_channel = int(os.getenv("DATABASE_CHANNEL_ID", "0") or 0)
    ids = _source_ids(config)
    rows = [[btn(f"📥 {source}" + (" (env)" if source == env_channel else ""), f"ad:src:{source}")] for source in ids]
    rows.append([btn("➕ Add source", "ad:ch:src:set")])
    text = f"{ROLES['src']}\n\n{_ROLE_HELP['src']}\n\n" + (
        f"{len(ids)} source channel(s). Tap one to check or remove it."
        if ids
        else "⚠️ No source channel is set."
    )
    return (note + "\n\n" if note else "") + text, screen(rows, back=CHANNELS)


async def source_view(source: int, note=""):
    env_channel = int(os.getenv("DATABASE_CHANNEL_ID", "0") or 0)
    text = f"📥 <b>Source</b> <code>{source}</code>"
    if source == env_channel:
        text += "\n\nThis one comes from <code>DATABASE_CHANNEL_ID</code> in your hosting panel; change it there."
    rows = [[btn("🔍 Check", f"ad:src:{source}:chk")]]
    if source != env_channel:
        rows[0].append(btn("🗑 Remove", f"ad:src:{source}:rm"))
    return (note + "\n\n" if note else "") + text, screen(rows, back="ad:ch:src", back_label="Sources")


async def save_channel_role(role, verified: VerifiedChannel):
    if role == "src":
        from plugins.live_library import store

        await db.add_db_channel(verified.chat_id)
        await store().watch(verified.chat_id)
    elif role == "rel":
        await db.update_config_fields(
            {
                "update_channel_id": verified.chat_id,
                "update_channel": verified.link,
                "release_posts_enabled": False,
                "release_preview_destination": 0,
            }
        )
    else:
        await db.update_config(_ROLE_CONFIG_KEY[role], verified.chat_id)


async def clear_channel_role(role):
    if role == "rel":
        await db.update_config_fields({"update_channel_id": 0, "update_channel": "", "release_posts_enabled": False})
    elif role in _ROLE_CONFIG_KEY:
        await db.update_config(_ROLE_CONFIG_KEY[role], 0)
    elif role == "grp":
        await db.update_config("main_group", "")
    elif role == "main":
        await db.update_config("main_channel_link", "")


def channel_prompt_text(role, error=""):
    needs = " with <b>Post Messages</b>" if role in POST_ROLES else ""
    text = (
        f"{ROLES[role]}\n\nSend the channel. Any of these works:\n"
        "• tap <b>📢 Pick a channel</b> on the keyboard below\n"
        "• paste <code>@username</code> or a <code>t.me</code> link\n"
        "• paste the numeric ID (private: <code>-100… https://t.me/+…</code>)\n"
        "• forward any post from that channel\n\n"
        f"The bot must be an admin there{needs}."
    )
    return text + (f"\n\n⚠️ {_html(error)}" if error else "")


def link_prompt_text(role, error=""):
    text = (
        f"{ROLES[role]}\n\n{_ROLE_HELP[role]}\n\n"
        "Send a Telegram link like <code>https://t.me/YourGroup</code> or "
        "<code>https://t.me/+invite</code>."
    )
    return text + (f"\n\n⚠️ {_html(error)}" if error else "")


# ── ACCESS GATES ──────────────────────────────────────────────────────────────


def _interval_label(gate):
    seconds = int(gate.get("interval_seconds") or 0)
    return f"{seconds // 3600}h" if seconds >= 3600 else f"{max(1, seconds // 60)} min"


def _gate_line(index, gate):
    healthy, reason = access_gate_health(gate)
    mode = "Required" if gate["mode"] == "required" else "Timed"
    line = (
        f"{'✅' if healthy else '⚠️'} {index}. <b>{mode}</b> · every {_interval_label(gate)} · "
        f"{_html(gate.get('label') or '')} <code>{_html(gate.get('id') or 'missing ID')}</code>"
    )
    if gate.get("join_request"):
        line += " · join request counts"
    if not gate.get("enabled", True):
        line += " · off"
    return line + ("" if healthy else f"\n   Fix: {_html(reason)}")


async def save_gates(gates):
    await db.update_config_fields(
        {"access_gates": gates, "access_gates_schema_version": CANONICAL_SCHEMA_VERSION}
    )


async def gates_view(note=""):
    await db.migrate_access_gates()
    config = await db.get_config()
    gates = editable_gates(config)
    rows = [
        [btn(f"{index}. {'🔒 Required' if gate['mode'] == 'required' else '⏱ Timed'} · {str(gate.get('label') or gate.get('id'))[:20]}", f"ad:gt:k:{gate['key']}")]
        for index, gate in enumerate(gates, 1)
    ]
    rows.append([btn("➕ Add gate", "ad:gt:add"), btn("♻️ Refresh links", "ad:gt:links")])
    text = (
        "🔐 <b>Access Gates</b>\n\n"
        "Users pass every gate before a file is delivered.\n"
        "Required: checked every 15 min. Timed: once per interval.\n\n"
        + ("\n".join(_gate_line(i, gate) for i, gate in enumerate(gates, 1)) or "⚫ No gates. Everyone gets files.")
    )
    return (note + "\n\n" if note else "") + text, screen(rows, back=ROOT)


def _find_gate(config, key):
    return next((gate for gate in editable_gates(config) if gate["key"] == key), None)


async def gate_view(key, note=""):
    config = await db.get_config()
    gate = _find_gate(config, key)
    if gate is None:
        return await gates_view("⚠️ That gate no longer exists.")
    timed = gate["mode"] == "timed"
    rows = [[btn("🔒 Make Required" if timed else "⏱ Make Timed", f"ad:gt:k:{key}:mode")]]
    second = [btn("🗑 Remove", f"ad:gt:k:{key}:rm")]
    if timed:
        second.insert(0, btn("⏱ Interval", f"ad:gt:k:{key}:iv"))
    rows.append(second)
    text = "🔐 <b>Access Gate</b>\n\n" + _gate_line(1, gate).split(" ", 2)[2]
    if gate.get("link"):
        text += f"\nJoin link: <code>{_html(gate['link'])}</code>"
    return (note + "\n\n" if note else "") + text, screen(rows, back=GATES)


async def refresh_gate_links(client):
    config = await db.get_config()
    gates = editable_gates(config)
    refreshed = skipped = 0
    for index, gate in enumerate(gates):
        channel_id = gate.get("id")
        if not channel_id:
            skipped += 1
            continue
        try:
            target = int(channel_id) if str(channel_id).lstrip("-").isdigit() else channel_id
            chat = await client.get_chat(target)
            username = getattr(chat, "username", None)
            if username:
                link = f"https://t.me/{username}"
            else:
                invite = await client.create_chat_invite_link(
                    int(chat.id), creates_join_request=bool(gate.get("join_request"))
                )
                link = invite.invite_link
            gates[index] = {**gate, "link": link}
            refreshed += 1
        except Exception as error:
            report_internal_error(logger, "admin_refresh_invite", error, channel_id=channel_id)
            skipped += 1
    if refreshed:
        await save_gates(gates)
    return refreshed, skipped


# ── SECTION SCREENS ───────────────────────────────────────────────────────────


async def get_admin_menu_data():
    """Root panel: short status header and the six sections."""
    config = await db.get_config()
    total_files = await db.get_total_files()
    attention = attention_items(config)
    status = (
        "✅ Channels and gates look fine"
        if not attention
        else f"⚠️ Needs attention: {_html(', '.join(attention))}"
    )
    text = (
        f"🛠 <b>{_html(BRAND)} Control Center</b>\n\n"
        f"📚 Files  <code>{total_files:,}</code>\n"
        f"📰 New-release posts  <b>{'On' if config.get('release_posts_enabled') else 'Off'}</b>\n"
        f"🔧 Maintenance  <b>{'On' if config.get('maintenance_mode') else 'Off'}</b>\n"
        f"{status}"
    )
    markup = InlineKeyboardMarkup(
        [
            [btn("📡 Channels", CHANNELS), btn("🔐 Access Gates", GATES)],
            [btn("📚 Library", LIBRARY), btn("🎨 Look & Text", LOOK)],
            [btn("👥 Groups & Broadcast", GROUPS)],
            [btn("📊 Status & Backup", SYSTEM)],
            [btn("✕ Close", "close_data")],
        ]
    )
    return text, markup


async def library_view(note=""):
    from tmdb import tmdb_configured

    config = await db.get_config()
    total_files = await db.get_total_files()
    text = (
        "📚 <b>Library</b>\n\n"
        f"Files  <code>{total_files:,}</code>\n"
        f"New-release posts  <b>{'On' if config.get('release_posts_enabled') else 'Off'}</b>\n"
        f"TMDB  <b>{'Configured' if tmdb_configured() else 'Key missing'}</b>"
    )
    rows = [
        [btn("📡 Automatic Library", "live_status")],
        [btn("🔎 Find files", "fm_search"), btn("🧬 Duplicates", "fm_duplicates")],
        [btn("🧹 Keyword cleanup", "fm_bulkdelete"), btn("📋 Missing", "fm_missing")],
    ]
    return (note + "\n\n" if note else "") + text, screen(rows, back=ROOT)


def caption_template_problem(template: str) -> str | None:
    """What is wrong with a caption template, or None. It is used for every file."""
    sample = dict.fromkeys(
        ("filename", "raw_filename", "size", "quality", "codec", "lang", "username"), "x"
    )
    try:
        template.format(**sample, delete_minutes=5)
    except Exception as error:
        return f"the template has a mistake ({type(error).__name__}). Check the {{fields}}."
    return None


LOOK_FIELDS = {
    "welcome": "💬 Home text",
    "media": "🖼 Home media",
    "caption": "📝 Delivery caption",
    "autodel": "⏱ Auto-delete",
}


def _auto_delete_minutes(config):
    return max(1, int(config.get("auto_delete_time", 300) or 300) // 60)


async def look_view(note=""):
    config = await db.get_config()
    text = (
        "🎨 <b>Look &amp; Text</b>\n\n"
        f"Home text  <b>{'Custom' if config.get('welcome_text') else 'Default'}</b>\n"
        f"Home media  <b>{'Set' if config.get('start_media') else 'Not set'}</b>\n"
        f"Delivery caption  <b>{'Custom' if config.get('file_caption_template') else 'Default'}</b>\n"
        f"Auto-delete  <b>{_auto_delete_minutes(config)} min</b> (groups can override)\n"
        f"Forward protection  <b>{'On: files cannot be forwarded or saved' if config.get('protect_content') else 'Off'}</b>"
    )
    rows = [
        [btn(LOOK_FIELDS["welcome"], "ad:look:welcome"), btn(LOOK_FIELDS["media"], "ad:look:media")],
        [btn(LOOK_FIELDS["caption"], "ad:look:caption"), btn(LOOK_FIELDS["autodel"], "ad:look:autodel")],
        [btn(f"🔒 Forward protection: {'On' if config.get('protect_content') else 'Off'}", "ad:look:protect")],
    ]
    return (note + "\n\n" if note else "") + text, screen(rows, back=ROOT)


def look_prompt_text(field, config, error=""):
    if field == "welcome":
        text = (
            "💬 <b>Home text</b>\n\nSend the new /start message. Telegram HTML works "
            "(<code>&lt;b&gt;</code>, <code>&lt;i&gt;</code>, <code>&lt;blockquote&gt;</code>).\n"
            "<code>{mention}</code> tags the user, <code>{first_name}</code> is their name, "
            "<code>{total_files:,}</code> is the live file count."
        )
    elif field == "media":
        text = "🖼 <b>Home media</b>\n\nSend a direct link (for example Catbox) to an image, GIF or MP4."
    elif field == "caption":
        text = (
            "📝 <b>Delivery caption</b>\n\nThe text under every delivered file (the file itself is not renamed).\n"
            "Variables: <code>{filename}</code> <code>{raw_filename}</code> <code>{size}</code> "
            "<code>{quality}</code> <code>{codec}</code> <code>{lang}</code> <code>{username}</code> "
            "<code>{delete_minutes}</code>\n\nSend <code>clear</code> for the default caption."
        )
    else:
        text = (
            "⏱ <b>Auto-delete</b>\n\nHow long delivered files stay before deletion. "
            "Groups can override this in Groups &amp; Broadcast.\n"
            f"Send a number from <code>1</code> to <code>60</code> minutes.\n"
            f"Current: <code>{_auto_delete_minutes(config)}</code> minutes."
        )
    return text + (f"\n\n⚠️ {_html(error)}" if error else "")


async def groups_view(note=""):
    config = await db.get_config()
    whitelist = config.get("group_whitelist_mode", "blacklist") == "whitelist"
    text = (
        "👥 <b>Groups &amp; Broadcast</b>\n\n"
        + ("🔒 Whitelist mode: only approved groups work" if whitelist else "🔓 Open mode: all groups except banned")
        + f"\nConnected groups  <code>{await db.get_group_count():,}</code>"
    )
    rows = [
        [btn("⚙ Manage groups", "gm_settings_prompt"), btn("🔎 Find group", "gm_find")],
        [btn("🔓 Switch to open mode" if whitelist else "🔒 Switch to whitelist", "ad:grp:mode")],
        [btn("📣 Broadcast Center", "broadcast_jobs_menu")],
    ]
    return (note + "\n\n" if note else "") + text, screen(rows, back=ROOT)


async def group_mode_confirm_view():
    config = await db.get_config()
    whitelist = config.get("group_whitelist_mode", "blacklist") == "whitelist"
    if whitelist:
        text = "🔓 <b>Switch to open mode?</b>\n\nEvery group except banned ones will be able to use the bot."
    else:
        text = (
            "🔒 <b>Switch to whitelist mode?</b>\n\nOnly groups you approved in Manage groups "
            "will keep working. All other groups stop getting results."
        )
    rows = [[btn("✅ Yes, switch", "ad:grp:mode:y")]]
    return text, screen(rows, back=GROUPS)


async def system_view(note=""):
    config = await db.get_config()
    maintenance = bool(config.get("maintenance_mode"))
    text = (
        "📊 <b>Status &amp; Backup</b>\n\n"
        f"🔧 Maintenance  <b>{'On: users see the maintenance message' if maintenance else 'Off'}</b>\n"
        "Backups skip private invite links, IDs and source channels."
    )
    rows = [
        [InlineKeyboardButton("📊 Analytics", callback_data="admin_stats"), btn("🧪 Diagnostics", "ad:sys:diag")],
        [btn("🔧 Maintenance: turn " + ("off" if maintenance else "on"), "ad:sys:maint")],
        [btn("⬇ Export backup", "admin_export_config"), btn("⬆ Restore backup", "ad:sys:restore")],
    ]
    return (note + "\n\n" if note else "") + text, screen(rows, back=ROOT)


# ── ROUTER ────────────────────────────────────────────────────────────────────


async def _leave_prompt(client, admin_id):
    await _clear_state(admin_id)
    await drop_picker(client, admin_id)


def _cancel_markup(target):
    return screen([[btn("✕ Cancel", target)]])


async def route(client, callback, data):
    """Render the screen or run the action named by an ``ad:`` callback."""
    admin_id = callback.from_user.id
    parts = data.split(":")
    section = parts[1] if len(parts) > 1 else "root"
    rest = parts[2:]

    async def show(view):
        text, markup = view
        await nav(callback, text, markup, parse_mode=HTML)

    # Opening a prompt sets state below; every other tap closes an open one.
    await _leave_prompt(client, admin_id)

    if section == "root":
        return await show(await get_admin_menu_data())

    if section == "ch":
        if not rest:
            return await show(await channels_view())
        if rest[0] == "check":
            return await channel_health_check(client, callback)
        role = rest[0]
        if role not in ROLES:
            return await show(await channels_view())
        action = rest[1] if len(rest) > 1 else ""
        if action == "set":
            if role in LINK_ROLES:
                return await open_prompt(
                    callback, f"ad_link:{role}", link_prompt_text(role), _cancel_markup(f"ad:ch:{role}"), parse_mode=HTML
                )
            await open_prompt(
                callback, f"ad_ch:{role}", channel_prompt_text(role), _cancel_markup(f"ad:ch:{role}"), parse_mode=HTML
            )
            await send_picker(
                client, callback.message.chat.id, admin_id, PICKER_IDS[role], post_messages=role in POST_ROLES
            )
            return
        if action == "chk" and role in CHANNEL_ROLES:
            config = await db.get_config()
            channel_id = int(config.get("update_channel_id") or 0) if role == "rel" else int(
                config.get(_ROLE_CONFIG_KEY.get(role, ""), 0) or 0
            )
            try:
                if not channel_id:
                    raise ChannelConfigurationError("Nothing is set yet.")
                verified = await check_channel(client, channel_id, need_post=role in POST_ROLES)
                note = f"✅ Check passed: {_html(verified.title)}"
            except ChannelConfigurationError as error:
                note = f"⚠️ Check failed: {_html(str(error))}"
            return await show(await role_view(role, note))
        if action == "rm":
            text = f"🗑 <b>Clear {ROLES[role]}?</b>\n\nYou can set it again any time."
            return await show((text, screen([[btn("🗑 Yes, clear", f"ad:ch:{role}:rmy")]], back=f"ad:ch:{role}")))
        if action == "rmy":
            await clear_channel_role(role)
            return await show(await role_view(role, "✅ Cleared"))
        return await show(await role_view(role))

    if section == "src":
        try:
            source = int(rest[0])
        except (IndexError, ValueError):
            return await show(await sources_view())
        action = rest[1] if len(rest) > 1 else ""
        env_channel = int(os.getenv("DATABASE_CHANNEL_ID", "0") or 0)
        if action == "chk":
            try:
                await check_channel(client, source)
                note = "✅ Check passed: the bot is an admin there."
            except ChannelConfigurationError as error:
                note = f"⚠️ Check failed: {_html(str(error))}"
            return await show(await source_view(source, note))
        if action == "rm" and source != env_channel:
            text = f"🗑 <b>Remove source</b> <code>{source}</code>?\n\nNew posts there will no longer be indexed. Indexed files stay."
            return await show((text, screen([[btn("🗑 Yes, remove", f"ad:src:{source}:rmy")]], back=f"ad:src:{source}", back_label="Source")))
        if action == "rmy" and source != env_channel:
            await db.remove_db_channel(source)
            return await show(await sources_view(f"✅ Source <code>{source}</code> removed"))
        return await show(await source_view(source))

    if section == "gt":
        if not rest:
            return await show(await gates_view())
        if rest[0] == "links":
            await nav(callback, "♻️ <b>Refreshing join links…</b>", None, parse_mode=HTML)
            refreshed, skipped = await refresh_gate_links(client)
            text, markup = await gates_view(f"♻️ Refreshed {refreshed} link(s), skipped {skipped}.")
            return await _edit(callback, text, markup)
        if rest[0] == "add":
            if len(rest) > 1 and rest[1] in {"required", "timed"}:
                mode = rest[1]
                text = (
                    f"➕ <b>Add {'Required' if mode == 'required' else 'Timed'} gate</b>\n\n"
                    "Send the channel: tap <b>📢 Pick a channel</b> below, paste <code>@username</code>, "
                    "a <code>t.me</code> link, the numeric ID (private: <code>-100… https://t.me/+…</code>) "
                    "or forward a post from it.\n\nThe bot must be an admin there."
                )
                await open_prompt(callback, f"ad_gate:{mode}", text, _cancel_markup(GATES), parse_mode=HTML)
                await send_picker(client, callback.message.chat.id, admin_id, GATE_PICKER_ID, invite_users=True)
                return
            text = (
                "➕ <b>Add access gate</b>\n\n"
                "🔒 Required: users must be members; checked every 15 min.\n"
                "⏱ Timed: checked once per interval (default 24h); a join request counts."
            )
            rows = [[btn("🔒 Required", "ad:gt:add:required"), btn("⏱ Timed", "ad:gt:add:timed")]]
            return await show((text, screen(rows, back=GATES)))
        if rest[0] == "k" and len(rest) > 1:
            key, action = rest[1], (rest[2] if len(rest) > 2 else "")
            config = await db.get_config()
            gates = editable_gates(config)
            gate = next((item for item in gates if item["key"] == key), None)
            if gate is None:
                return await show(await gates_view("⚠️ That gate no longer exists."))
            if action == "mode":
                gates = toggle_gate_mode(gates, key)
                await save_gates(gates)
                new_key = next(item["key"] for item in gates if item.get("id") == gate.get("id"))
                return await show(await gate_view(new_key, "✅ Gate updated"))
            if action == "iv" and gate["mode"] == "timed":
                text = (
                    "⏱ <b>Gate interval</b>\n\nHow often a user is checked again, in hours "
                    f"(<code>1</code>–<code>720</code>).\nCurrent: <code>{_interval_label(gate)}</code>."
                )
                return await open_prompt(callback, f"ad_gate_iv:{key}", text, _cancel_markup(f"ad:gt:k:{key}"), parse_mode=HTML)
            if action == "rm":
                text = "🗑 <b>Remove this gate?</b>\n\nUsers will no longer need to join this channel."
                return await show((text, screen([[btn("🗑 Yes, remove", f"ad:gt:k:{key}:rmy")]], back=f"ad:gt:k:{key}", back_label="Gate")))
            if action == "rmy":
                await save_gates(remove_gate(gates, key))
                return await show(await gates_view("✅ Gate removed"))
            return await show(await gate_view(key))
        return await show(await gates_view())

    if section == "lib":
        return await show(await library_view())

    if section == "look":
        field = rest[0] if rest else ""
        if field == "protect":
            config = await db.get_config()
            await db.update_config("protect_content", not config.get("protect_content"))
            return await show(await look_view())
        if field in LOOK_FIELDS:
            config = await db.get_config()
            return await open_prompt(
                callback, f"ad_look:{field}", look_prompt_text(field, config), _cancel_markup(LOOK), parse_mode=HTML
            )
        return await show(await look_view())

    if section == "grp":
        if rest[:1] == ["mode"]:
            if rest[1:2] == ["y"]:
                config = await db.get_config()
                new_mode = "blacklist" if config.get("group_whitelist_mode") == "whitelist" else "whitelist"
                await db.update_config("group_whitelist_mode", new_mode)
                label = "✅ Whitelist mode is on" if new_mode == "whitelist" else "✅ Open mode is on"
                return await show(await groups_view(label))
            return await show(await group_mode_confirm_view())
        return await show(await groups_view())

    if section == "sys":
        action = rest[0] if rest else ""
        if action == "maint":
            config = await db.get_config()
            new_val = not config.get("maintenance_mode", False)
            await db.update_config("maintenance_mode", new_val)
            return await show(await system_view(f"✅ Maintenance is {'ON' if new_val else 'OFF'}"))
        if action == "diag":
            return await known_issues_check(client, callback)
        if action == "restore":
            text = (
                "⬆ <b>Restore backup</b>\n\nSend the <code>.json</code> backup file as a document. "
                "You will see every change before anything is applied.\n"
                "Log channel, admin ID and source channels are never changed."
            )
            return await open_prompt(callback, "restore_config_file", text, _cancel_markup(SYSTEM), parse_mode=HTML)
        return await show(await system_view())

    return await show(await get_admin_menu_data())


_ACTION_TOASTS = (
    ("ad:ch:check", "Checking…"),
    ("ad:sys:diag", "Checking…"),
    ("ad:gt:links", "Refreshing…"),
    ("ad:sys:maint", "Switching…"),
    ("ad:grp:mode:y", "Switching…"),
)


def toast_for(data: str):
    """Toast decided before any I/O (Telegram's answer deadline is short)."""
    for prefix, toast in _ACTION_TOASTS:
        if data == prefix:
            return toast
    if data.endswith(":chk"):
        return "Checking…"
    if data.endswith((":rmy", ":mode")):
        return "Saving…"
    return None


@Client.on_callback_query(filters.regex(r"^ad:") & filters.user(ADMIN_ID))
async def admin_router(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, toast_for(callback.data))
    await route(client, callback, callback.data)


# Callback names used by earlier panel versions. Old messages in chats still
# carry them; each opens the screen that now holds that feature. None of them
# performs an action by itself.
LEGACY_ROUTES = {
    "back_to_admin": ROOT,
    "admin_cat_library": LIBRARY,
    "admin_cat_appearance": LOOK,
    "admin_cat_users": GATES,
    "admin_cat_settings": GROUPS,  # Broadcast Center's Back still uses it
    "admin_cat_health": SYSTEM,
    "admin_toggle_maintenance": SYSTEM,
    "admin_restore_config": SYSTEM,
    "home_screen_menu": LOOK,
    "releases_channel_menu": "ad:ch:rel",
    "releases_channel_clear": "ad:ch:rel",
    "db_chan_menu": "ad:ch:src",
    "channel_health_check": "ad:ch:check",
    "known_issues_check": "ad:sys:diag",
    "verification_gates_menu": GATES,
    "fsub_menu": GATES,
    "fsub_refresh_links": GATES,
    "req_fsub_menu": GATES,
    "req_fsub_add": GATES,
    "req_fsub_remove": GATES,
    "req_fsub_interval": GATES,
    "two_stage_menu": GATES,
    "twostage_remove1": GATES,
    "twostage_remove2": GATES,
    "file_manager_menu": LIBRARY,
    "fm_editname": LIBRARY,
    "fm_bylang": LIBRARY,
    "fm_migrate": LIBRARY,
    "fm_delete_all_dupes": LIBRARY,
    "fm_delete_all_dupes_confirm": LIBRARY,
    "group_manager_menu": GROUPS,
    "gm_list": GROUPS,
    "gm_ban_prompt": GROUPS,
    "gm_unban_prompt": GROUPS,
    "gm_broadcast_prompt": GROUPS,
    "gm_toggle_mode": "ad:grp:mode",
    "edit_maingroup": "ad:ch:grp",
    "edit_update": "ad:ch:rel",
    "edit_updatechid": "ad:ch:rel",
    "edit_releaseschannel": "ad:ch:rel",
    "edit_requestchannel": "ad:ch:inbox",
    "edit_logchannel": "ad:ch:log",
    "edit_adddb": "ad:ch:src",
    "edit_remdb": "ad:ch:src",
    "edit_addfsub": GATES,
    "edit_remfsub": GATES,
    "edit_twostage1": GATES,
    "edit_twostage2": GATES,
    "edit_media": LOOK,
    "edit_welcometext": LOOK,
    "edit_captiontemplate": LOOK,
    "edit_autodeletetime": LOOK,
    "edit_restore_config": SYSTEM,
}
_LEGACY_PREFIX_ROUTES = {
    "fm_migrate_confirm#": LIBRARY,
    "fm_dupe_review#": LIBRARY,
    "fm_dupe_delete#": LIBRARY,
}


def legacy_target(data: str) -> str:
    if data in LEGACY_ROUTES:
        return LEGACY_ROUTES[data]
    for prefix, target in _LEGACY_PREFIX_ROUTES.items():
        if data.startswith(prefix):
            return target
    return ROOT


_LEGACY_PATTERN = (
    r"^(?:"
    + "|".join(re.escape(name) for name in LEGACY_ROUTES)
    + r")$|^(?:"
    + "|".join(re.escape(prefix) for prefix in _LEGACY_PREFIX_ROUTES)
    + r")|^edit_\w+$"
)


@Client.on_callback_query(filters.regex(_LEGACY_PATTERN) & filters.user(ADMIN_ID))
async def legacy_admin_callback(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback)
    await route(client, callback, legacy_target(callback.data))


@Client.on_callback_query(filters.regex(r"^(?:ad:|admin_|fm_|gm_)") & filters.user(ADMIN_ID), group=5)
async def unanswered_admin_tap(client: Client, callback: CallbackQuery):
    """Safety net: an admin tap no handler answered lands on the root panel
    instead of spinning (these prefixes skip the readiness gate's answer)."""
    if getattr(callback, "_hub_answered", False):
        return
    await answer_callback_safely(callback)
    await route(client, callback, ROOT)


# ── DASHBOARD ────────────────────────────────────────────────────────────────


@Client.on_message(filters.command("admin") & filters.private & filters.user(ADMIN_ID))
async def admin_panel(client: Client, message: Message):
    # A double-tapped /admin (or a re-delivered update) posts one panel only.
    if not await local_state.claim_once("admin-panel-open", message.from_user.id, 3):
        return
    await _leave_prompt(client, message.from_user.id)
    text, markup = await get_admin_menu_data()
    await message.reply_text(text=text, reply_markup=markup, reply_parameters=None, parse_mode=HTML, **_no_preview())


# ── STATS ─────────────────────────────────────────────────────────────────────


def _analytics_markup(active="overview"):
    labels = {
        "overview": "📊 Overview",
        "library": "🌐 Library",
        "activity": "🏆 Activity",
        "health": "🩺 Health",
    }
    callbacks = {
        "overview": "admin_stats",
        "library": "admin_stats_library",
        "activity": "admin_stats_activity",
        "health": "admin_stats_health",
    }
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(labels["overview"], callback_data=callbacks["overview"]),
                InlineKeyboardButton(labels["library"], callback_data=callbacks["library"]),
            ],
            [
                InlineKeyboardButton(labels["activity"], callback_data=callbacks["activity"]),
                InlineKeyboardButton(labels["health"], callback_data=callbacks["health"]),
            ],
            [
                InlineKeyboardButton("↻ Refresh", callback_data=callbacks[active]),
                back_btn(SYSTEM),
            ],
        ]
    )


def _cluster_status_line(health: dict) -> str:
    state = str(health.get("state") or "checking")
    size = health.get("size_mb")
    state_ui = {
        "healthy": ("🟢", "Healthy"),
        "near_limit": ("🟠", "Near limit"),
        "full": ("🔴", "Full"),
        "unavailable": ("🔴", "Offline"),
        "capacity_unknown": ("🟡", "Capacity unknown"),
        "quarantined": ("🔒", "Needs migration"),
        "checking": ("🟡", "Checking"),
    }
    icon, label = state_ui.get(state, ("🟡", state.replace("_", " ").title()))
    if isinstance(size, (int, float)) and size != float("inf"):
        fill = max(0, min(10, round((float(size) / CAPACITY_LIMIT_MB) * 10)))
        bar = "▰" * fill + "▱" * (10 - fill)
        usage = f"`{float(size):.1f} MB`"
    else:
        bar = "▱" * 10
        usage = "`Unavailable`"
    return (
        f"{icon} **Cluster {health.get('cluster')}** • {label}\n"
        f"`{bar}`  {usage}"
    )


async def _show_analytics_page(callback, text, active):
    try:
        await callback.message.edit_text(text[:4000], reply_markup=_analytics_markup(active))
    except MessageNotModified:
        # A quick refresh can legitimately produce the same live snapshot.
        # The callback was already acknowledged, so this is a successful no-op.
        pass


@Client.on_callback_query(filters.regex(r"^admin_stats$") & filters.user(ADMIN_ID))
async def show_stats(client: Client, callback: CallbackQuery):
    """Fast overview; expensive breakdowns live on their own pages."""
    await answer_callback_safely(callback, "Refreshing analytics…")
    total_users, total_banned, total_files, _, total_groups = await db.get_bot_stats()
    health = db.shard_health_snapshot()
    unavailable = db.unavailable_shards()
    coverage = "Complete" if not unavailable else f"Last-known • C{', C'.join(map(str, unavailable))} offline"
    cache = db.cache_metrics().get("queries", {})
    hits = int(cache.get("hits", 0))
    misses = int(cache.get("misses", 0))
    hit_rate = (hits * 100 / (hits + misses)) if hits + misses else 0.0
    workload = await workload_snapshot()
    ops_note = (
        "🟢 Dedicated operations database"
        if db.operations_db is not None
        else "🟠 Operations share a movie cluster"
    )
    cluster_lines = "\n".join(_cluster_status_line(item) for item in health)
    text = (
        f"📊 **{BRAND} Analytics**\n"
        "Live, compact operational snapshot\n\n"
        "👥 **Audience**\n"
        f"Users  `{total_users:,}`   Groups  `{total_groups:,}`\n"
        f"Banned  `{total_banned:,}`\n\n"
        "📚 **Library**\n"
        f"Files  `{total_files:,}`\n"
        f"Coverage  `{coverage}`\n\n"
        f"💾 **Movie Shards**\n{cluster_lines or 'No movie shards configured'}\n\n"
        "⚡ **Live Performance**\n"
        f"Searches active  `{int(workload.get('search_active', 0))}` / "
        f"`{int(workload.get('search_capacity', 0))}`\n"
        f"Queue  `{int(workload.get('search_queue_depth', 0))}`   "
        f"Cache hit  `{hit_rate:.0f}%`\n"
        f"{ops_note}"
    )
    await _show_analytics_page(callback, text, "overview")


@Client.on_callback_query(filters.regex(r"^admin_stats_library$") & filters.user(ADMIN_ID))
async def show_stats_library(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "Loading library breakdown…")
    await callback.message.edit_text("🌐 **Library Analytics**\n\nCalculating language totals…")
    total_files = await db.get_total_files()
    lang_counts = await db.get_files_by_language()
    largest = max(lang_counts.values(), default=0)
    lines = []
    for language, count in sorted(lang_counts.items(), key=lambda item: item[1], reverse=True):
        if not count:
            continue
        fill = max(1, round((count / largest) * 8)) if largest else 0
        bar = "▰" * fill + "▱" * (8 - fill)
        percentage = count * 100 / total_files if total_files else 0.0
        lines.append(f"{bar}  **{language}**\n`{count:,}` files • `{percentage:.1f}%`")
    coverage = (
        "Complete across all connected shards."
        if not db.unavailable_shards()
        else "Partial: unavailable shards are excluded until they recover."
    )
    text = (
        "🌐 **Library Analytics**\n"
        f"`{total_files:,}` files currently known\n\n"
        + ("\n\n".join(lines) if lines else "No language tags detected.")
        + f"\n\nℹ️ {coverage}"
    )
    await _show_analytics_page(callback, text, "library")


@Client.on_callback_query(filters.regex(r"^admin_stats_activity$") & filters.user(ADMIN_ID))
async def show_stats_activity(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "Loading activity…")
    groups = await db.get_top_groups(limit=10)
    lines = []
    for position, group in enumerate(groups, 1):
        title = str(group.get("title") or "").strip()
        if not title or title == "?":
            title = "Unavailable group"
        lines.append(
            f"**{position}. {title[:32]}**\n`{int(group.get('search_count', 0)):,}` searches"
        )
    text = (
        "🏆 **Search Activity**\n"
        "Most active connected groups\n\n"
        + ("\n\n".join(lines) if lines else "No group search activity yet.")
        + "\n\nℹ️ No user search text or private data is shown."
    )
    await _show_analytics_page(callback, text, "activity")


@Client.on_callback_query(filters.regex(r"^admin_stats_health$") & filters.user(ADMIN_ID))
async def show_stats_health(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "Checking every MongoDB cluster…")
    await callback.message.edit_text("🩺 **System Health**\n\nRunning live connection checks…")
    health = await db.probe_shards(force=True)
    cluster_lines = "\n".join(_cluster_status_line(item) for item in health)
    workload = await workload_snapshot()
    cache = db.cache_metrics()
    operations = (
        "🟢 Dedicated and isolated"
        if db.operations_db is not None
        else "🔴 Unavailable • readiness violation"
    )
    text = (
        "🩺 **System Health**\n"
        "Fresh checks, not a stale snapshot\n\n"
        f"💾 **MongoDB**\n{cluster_lines}\n\n"
        f"🗂 **Operations Data**\n{operations}\n\n"
        "⚡ **Runtime**\n"
        f"Search queue  `{int(workload.get('search_queue_depth', 0))}`\n"
        f"Active searches  `{int(workload.get('search_active', 0))}`\n"
        f"Event-loop lag  `{int(workload.get('event_loop_lag_latest_ms', 0))} ms`\n"
        f"Search cache  `Memory • {int(cache.get('queries', {}).get('ttl_seconds', 0))}s TTL`"
    )
    await _show_analytics_page(callback, text, "health")


# ── CHANNEL HEALTH CHECK & DIAGNOSTICS ────────────────────────────────────────

# health_monitor names the old edit flows; send each Fix to its new screen.
_FIX_ROUTES = {
    "edit_logchannel": "ad:ch:log",
    "edit_requestchannel": "ad:ch:inbox",
    "releases_channel_menu": "ad:ch:rel",
    "db_chan_menu": "ad:ch:src",
    "verification_gates_menu": GATES,
}


async def channel_health_check(client, callback):
    """Live check of every configured channel, with a Fix button per problem."""
    from plugins.health_monitor import check_all_channels

    await nav(callback, "🩺 <b>Checking every channel…</b>", None, parse_mode=HTML)
    config = await db.get_config()
    checks = await check_all_channels(client, config)
    report_text = "🩺 **Channel Check**\n\n" + "\n".join(c["text"] for c in checks)
    rows, seen = [], set()
    for check in checks:
        target = _FIX_ROUTES.get(check.get("fix"), check.get("fix"))
        if check["ok"] is not True and target and target not in seen:
            seen.add(target)
            rows.append([btn(f"🔧 Fix: {check['label']}", target)])
    await _edit(callback, report_text[:4000], screen(rows, back=CHANNELS), parse_mode=None)


async def known_issues_check(client, callback):
    """Cluster capacity, whitelist misconfiguration, stuck tasks, missing keys."""
    from plugins.health_monitor import check_known_issues

    await nav(callback, "🧪 <b>Checking for known issues…</b>", None, parse_mode=HTML)
    config = await db.get_config()
    findings = await check_known_issues(client, config)
    report_text = "🧪 **Diagnostics**\n\n" + "\n\n".join(f["text"] for f in findings)
    await _edit(callback, report_text[:4000], screen([], back=SYSTEM), parse_mode=None)


# ── INPUT CATCHER ─────────────────────────────────────────────────────────────


def _is_own_state(state) -> bool:
    return bool(state) and (state.startswith("ad_") or state == "restore_config_file")


@Client.on_message(
    filters.private
    & filters.user(ADMIN_ID)
    & (filters.text | filters.forwarded | filters.chat_shared),
    group=-1,  # must win the race against filter.py's auto_filter (default group 0)
    # and bulk_indexer's forward handler, which never ContinuePropagate.
)
async def catch_admin_input(client: Client, message: Message):
    admin_id = message.from_user.id
    state = await _get_state(admin_id)
    if not _is_own_state(state):
        raise ContinuePropagation

    text = message.text or ""
    # Bot commands (/stats, /help, /release_*, …) are never a typed value.
    if text.startswith("/"):
        raise ContinuePropagation
    kind, _, arg = state.partition(":")
    channel_prompt = kind in {"ad_ch", "ad_gate"}
    if not channel_prompt and not text:
        raise ContinuePropagation  # e.g. a forwarded file for the bulk indexer

    if text.strip().casefold() == "cancel":
        await drop_picker(client, admin_id)
        await restore_prompt(client, admin_id, fallback_message=message)
        await remove_input(message)
        raise StopPropagation

    await remove_input(message)

    async def show(view, keep=False):
        body, markup = view
        if not keep:
            await drop_picker(client, admin_id)
        await edit_prompt(client, admin_id, body, markup, parse_mode=HTML, keep=keep, fallback=message)

    if kind == "ad_ch" and arg in CHANNEL_ROLES:
        try:
            identifier, supplied_link = channel_ref(message)
            verified = await check_channel(
                client,
                identifier,
                need_post=arg in POST_ROLES,
                want_link=arg == "rel",
                supplied_link=supplied_link,
            )
        except ChannelConfigurationError as error:
            await show((channel_prompt_text(arg, str(error)), _cancel_markup(f"ad:ch:{arg}")), keep=True)
            raise StopPropagation
        try:
            await save_channel_role(arg, verified)
        except Exception as error:
            reference = report_internal_error(logger, "admin_save_channel", error)
            await show((channel_prompt_text(arg, f"Could not save. Reference: {reference}"), _cancel_markup(f"ad:ch:{arg}")), keep=True)
            raise StopPropagation
        await show(await role_view(arg, f"✅ Saved: <b>{_html(verified.title)}</b>"))

    elif kind == "ad_link" and arg in LINK_ROLES:
        link = clean_tme_link(text)
        if not link:
            await show((link_prompt_text(arg, "That is not a https://t.me/… link."), _cancel_markup(f"ad:ch:{arg}")), keep=True)
            raise StopPropagation
        await db.update_config("main_group" if arg == "grp" else "main_channel_link", link)
        await show(await role_view(arg, "✅ Link saved"))

    elif kind == "ad_gate" and arg in {"required", "timed"}:
        try:
            identifier, supplied_link = channel_ref(message)
            raw = f"{identifier} {supplied_link}" if supplied_link else str(identifier)
            verified = await resolve_request_fsub_channel(client, raw)
            gates = add_gate(
                editable_gates(await db.get_config()),
                new_gate(verified.chat_id, verified.link, verified.title, arg),
            )
        except (ChannelConfigurationError, ValueError) as error:
            body = (
                f"➕ <b>Add {'Required' if arg == 'required' else 'Timed'} gate</b>\n\n"
                "Pick, paste or forward the channel again.\n\n"
                f"⚠️ {_html(str(error))}"
            )
            await show((body, _cancel_markup(GATES)), keep=True)
            raise StopPropagation
        await save_gates(gates)
        await show(await gates_view(f"✅ Gate added: <b>{_html(verified.title)}</b>"))

    elif kind == "ad_gate_iv":
        try:
            hours = int(text.strip())
            if not 1 <= hours <= 720:
                raise ValueError
        except ValueError:
            body = "⏱ <b>Gate interval</b>\n\nSend whole hours from 1 to 720.\n\n⚠️ That is not a valid number."
            await show((body, _cancel_markup(f"ad:gt:k:{arg}")), keep=True)
            raise StopPropagation
        config = await db.get_config()
        await save_gates(set_gate_interval(editable_gates(config), arg, hours * 3600))
        await show(await gate_view(arg, f"✅ Interval set to {hours}h"))

    elif kind == "ad_look" and arg in LOOK_FIELDS:
        config = await db.get_config()
        raw = text.strip()
        if arg == "welcome":
            await db.update_config("welcome_text", text)
            note = "✅ Home text saved. Send /start to see it."
        elif arg == "media":
            await db.update_config("start_media", raw)
            note = "✅ Home media saved"
        elif arg == "caption" and (problem := caption_template_problem(raw)):
            note = f"⚠️ Not saved: {problem}"
        elif arg == "caption":
            await db.update_config("file_caption_template", "" if raw.casefold() == "clear" else raw)
            note = "✅ Delivery caption " + ("reset" if raw.casefold() == "clear" else "saved")
        else:
            try:
                minutes = int(raw)
                if not 1 <= minutes <= 60:
                    raise ValueError
            except ValueError:
                await show((look_prompt_text(arg, config, "Send a whole number from 1 to 60."), _cancel_markup(LOOK)), keep=True)
                raise StopPropagation
            await db.update_config("auto_delete_time", minutes * 60)
            note = f"✅ Auto-delete set to {minutes} min"
        await show(await look_view(note))

    elif state == "restore_config_file":
        body = "⬆ <b>Restore backup</b>\n\n⚠️ Send the backup as a <code>.json</code> document, not as text."
        await show((body, _cancel_markup(SYSTEM)), keep=True)

    else:
        await _leave_prompt(client, admin_id)
    raise StopPropagation


# ── EXPLICIT /cancel COMMAND ─────────────────────────────────────────────────
# Handles /cancel as a real command so it NEVER leaks to filter.py as a search query.


@Client.on_message(filters.command("cancel") & filters.private & filters.user(ADMIN_ID), group=0)
async def cancel_cmd(client: Client, message: Message):
    await drop_picker(client, message.from_user.id)
    restored = await restore_prompt(client, message.from_user.id, fallback_message=message)
    if not restored:
        await _clear_state(message.from_user.id)
    try:
        await message.delete()
    except Exception:
        pass
    raise StopPropagation


# ── SECURITY COMMANDS ─────────────────────────────────────────────────────────


@Client.on_message(filters.command("ban") & filters.private & filters.user(ADMIN_ID))
async def ban_user_cmd(client: Client, message: Message):
    if len(message.command) < 2:
        return await message.reply_text("⚠️ **Usage:** `/ban [user_id]`")
    try:
        user_id = int(message.command[1])
    except ValueError:
        return await message.reply_text("❌ Invalid user ID. Must be a number like `123456789`.")
    await db.ban_user(user_id)
    await message.reply_text(f"✅ **User `{user_id}` has been permanently banned.**")


@Client.on_message(filters.command("unban") & filters.private & filters.user(ADMIN_ID))
async def unban_user_cmd(client: Client, message: Message):
    if len(message.command) < 2:
        return await message.reply_text("⚠️ **Usage:** `/unban [user_id]`")
    try:
        user_id = int(message.command[1])
    except ValueError:
        return await message.reply_text("❌ Invalid user ID. Must be a number like `123456789`.")
    await db.unban_user(user_id)
    await message.reply_text(f"✅ **User `{user_id}` has been unbanned.**")


# ── DELETION COMMANDS ─────────────────────────────────────────────────────────


@Client.on_message(filters.command("reset_index_progress") & filters.private & filters.user(ADMIN_ID))
async def reset_index_progress_cmd(client: Client, message: Message):
    """
    /reset_index_progress         - clears ALL channels saved progress
    /reset_index_progress <id>    - clears only that channel
    Use before re-indexing a channel you already indexed,
    or after wiping MongoDB so the bot starts from message 1.
    """
    args = message.command
    if len(args) > 1:
        try:
            chat_id = int(args[1])
        except ValueError:
            return await message.reply_text(
                "Invalid channel ID. Use a numeric ID like -1001234567890.", reply_parameters=None
            )
        await db.clear_index_progress(chat_id)
        await message.reply_text(
            "Index progress cleared for that channel.\n\nIndexing will start from message 1 next time.",
            reply_parameters=None,
        )
    else:
        await db.clear_index_progress(chat_id=None)
        await message.reply_text(
            "All index progress cleared.\n\nIndexing will start from message 1 for all channels next time.",
            reply_parameters=None,
        )


@Client.on_message(filters.command("reset_db") & filters.private & filters.user(ADMIN_ID))
async def reset_db_cmd(client: Client, message: Message):
    await local_state.set_json("admin-reset-confirm", message.from_user.id, {"ready": True}, 60)
    await message.reply_text(
        "⚠️ **WARNING: NUCLEAR OPTION** ⚠️\n\n"
        "Are you absolutely sure you want to completely wipe ALL files, users, and bans across all 5 clusters?\n\n"
        "To confirm, reply to this message with: `/confirm_reset`",
        reply_parameters=None,
    )


@Client.on_message(filters.command("confirm_reset") & filters.private & filters.user(ADMIN_ID))
async def confirm_reset_cmd(client: Client, message: Message):
    confirmation = await local_state.get_json("admin-reset-confirm", message.from_user.id)
    await local_state.delete("admin-reset-confirm", message.from_user.id)
    if not confirmation:
        return await message.reply_text("Reset confirmation is missing or expired. Run /reset_db first.")
    status = await message.reply_text("☢️ **Nuking the database...**")
    try:
        await db.reset_database()
    except Exception as error:
        reference = report_internal_error(logger, "admin_reset_database", error)
        return await status.edit_text(f"❌ **Reset aborted or incomplete.** Reference: `{reference}`")
    await status.edit_text("✅ **Database has been completely wiped.** You now have a clean slate.")


# ── /stats COMMAND ────────────────────────────────────────────────────────────
# Quick stats for admin — works instantly on mobile without opening the full panel


@Client.on_message(filters.command("stats") & filters.private & filters.user(ADMIN_ID))
async def stats_cmd(client: Client, message: Message):
    msg = await message.reply_text("⏳ Fetching live stats...", reply_parameters=None)
    total_users, total_banned, total_files, db_sizes, total_groups = await db.get_bot_stats()

    text = (
        f"📊 **{BRAND} Quick Stats**\n\n"
        f"👥 **Users:** `{total_users:,}`\n"
        f"🏘 **Groups:** `{total_groups:,}`\n"
        f"📁 **Total Files:** `{total_files:,}`\n"
        f"🚫 **Banned:** `{total_banned}`\n\n"
        f"💾 **Clusters:**\n"
    )
    for db_num, size in db_sizes:
        if isinstance(size, (int, float)) and size != float("inf"):
            fill = max(0, min(10, int((size / CAPACITY_LIMIT_MB) * 10)))
            bar = "█" * fill + "░" * (10 - fill)
            text += f"├ Cluster {db_num}: [{bar}] `{size:.1f} MB`\n"
        else:
            text += f"├ Cluster {db_num}: [{('░' * 10)}] `Unavailable`\n"

    await msg.edit_text(text)


# ── /help COMMAND ─────────────────────────────────────────────────────────────
# Works in both PM and groups. In groups it auto-deletes after 30 seconds.


@Client.on_message(filters.command("help"))
async def help_cmd(client: Client, message: Message):
    steps = "\n".join(f"{i}. {s}" for i, s in enumerate(HELP_STEPS_EN, 1))
    help_text = (
        f"📖 <b>How to use {BRAND}</b>\n\n"
        f"<blockquote>{steps}</blockquote>\n\n"
        f"🎬 <b>Examples:</b>\n"
        f"<code>Leo</code>  •  <code>Aadujeevitham</code>  •  <code>KGF 2</code>\n\n"
        f"❓ {HELP_FOOTER_EN}"
    )

    is_group = message.chat.type.name in ["GROUP", "SUPERGROUP"]

    markup = None
    if is_group:
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🤖 Search in PM", url=f"https://t.me/{client.me.username}?start=start")]]
        )

    help_msg = await message.reply_text(
        help_text, reply_markup=markup, parse_mode=ParseMode.HTML, reply_parameters=None
    )

    # Persist group cleanup so it survives a restart without a sleeping task.
    if is_group:
        await db.schedule_deletion(help_msg.chat.id, help_msg.id, 30)
        await db.schedule_deletion(message.chat.id, message.id, 30)


# ── EXPORT CONFIG ─────────────────────────────────────────────────────────────


@Client.on_callback_query(filters.regex(r"^admin_export_config$") & filters.user(ADMIN_ID))
async def export_config(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "📥 Preparing export...", show_alert=False)
    config_data = await db.export_config()
    config_json = json.dumps(config_data, indent=2, default=str)

    buf = io.BytesIO(config_json.encode())
    buf.name = "bot_config_backup.json"
    await callback.message.reply_document(
        document=buf,
        caption=f"📥 **{BRAND} Config Backup**\n\nPrivate invite links are redacted. "
        "Use Restore backup to apply the remaining settings.",
    )


# ── RESTORE CONFIG ────────────────────────────────────────────────────────────


@Client.on_message(filters.private & filters.document & filters.user(ADMIN_ID))
async def handle_config_restore_file(client: Client, message: Message):
    state = await _get_state(message.from_user.id)
    if state != "restore_config_file":
        # Not a config restore — let the message propagate to other handlers (e.g. forward_indexer)
        raise ContinuePropagation

    sys_back = screen([], back=SYSTEM)
    file_name = message.document.file_name or ""
    if not file_name.casefold().endswith(".json"):
        return await message.reply_text("❌ Please send a `.json` file.", reply_markup=sys_back)

    file_size = message.document.file_size
    if file_size is None or file_size > MAX_CONFIG_BACKUP_BYTES:
        return await message.reply_text(
            f"Backup must report a size no larger than {MAX_CONFIG_BACKUP_BYTES // 1024} KiB.",
            reply_markup=sys_back,
        )

    await _clear_state(message.from_user.id)
    file_bytes = None
    try:
        file_bytes = await client.download_media(message.document, in_memory=True)
        raw = file_bytes.getvalue()
        if len(raw) > MAX_CONFIG_BACKUP_BYTES:
            raise ValueError("downloaded backup exceeds the size limit")
        config_data = await asyncio.to_thread(_parse_config_backup, raw)
        if not config_data:
            raise ValueError("backup contains no restorable settings")

        current = await db.get_config()
        changes = {key: value for key, value in config_data.items() if current.get(key) != value}
        if not changes:
            return await message.reply_text(
                "No configuration changes were found in this backup.",
                reply_markup=sys_back,
            )

        await local_state.set_json(
            "admin-restore-confirm",
            message.from_user.id,
            {"changes": changes},
            CONFIG_RESTORE_CONFIRM_SECONDS,
        )
        await message.reply_text(
            _format_restore_diff(current, changes),
            parse_mode=ParseMode.DISABLED,
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("Apply restore", callback_data="admin_restore_apply"),
                        InlineKeyboardButton("Cancel", callback_data="admin_restore_cancel"),
                    ]
                ]
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        await message.reply_text(f"Invalid config backup: {exc}", reply_markup=sys_back)
    except Exception:
        logger.exception("Config restore preview failed")
        await message.reply_text(
            "Config restore preview failed. No settings were changed.",
            reply_markup=sys_back,
        )
    finally:
        if file_bytes is not None:
            file_bytes.close()


async def resync_release_channel(client, link: str, current_id: int) -> str:
    """A restored New Releases link must point posts at the same channel."""
    if not link:
        await db.update_config_fields({"update_channel_id": 0, "release_posts_enabled": False})
        return ""
    try:
        identifier, _ = parse_request_fsub_input(link or "")
        verified = await check_channel(client, identifier, need_post=True)
    except Exception:
        await db.update_config_fields({"update_channel_id": 0, "release_posts_enabled": False})
        return "\n⚠️ The New Releases link from the backup could not be checked. Set it again in Channels."
    if verified.chat_id != current_id:
        await db.update_config_fields(
            {"update_channel_id": verified.chat_id, "release_posts_enabled": False, "release_preview_destination": 0}
        )
        return "\nNew Releases now posts to the restored channel (posts paused until you preview)."
    return ""


@Client.on_callback_query(filters.regex(r"^admin_restore_apply$") & filters.user(ADMIN_ID))
async def apply_config_restore(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback, "Restoring…")
    pending = await local_state.get_json("admin-restore-confirm", callback.from_user.id)
    await local_state.delete("admin-restore-confirm", callback.from_user.id)
    sys_back = screen([], back=SYSTEM)
    if not pending:
        return await _edit(callback, "Restore preview expired. Upload the backup again.", sys_back, parse_mode=None)
    current_release_id = int((await db.get_config()).get("update_channel_id") or 0)
    try:
        success = await db.restore_config(pending["changes"])
    except ValueError as exc:
        return await _edit(callback, f"Restore rejected: {exc}", sys_back, parse_mode=None)
    if not success:
        return await _edit(callback, "No safe settings were restored.", sys_back, parse_mode=None)
    note = ""
    if "update_channel" in pending["changes"]:
        note = await resync_release_channel(client, pending["changes"]["update_channel"], current_release_id)
    await _edit(
        callback,
        f"Config restored: {len(pending['changes'])} setting(s) changed.\nProtected fields were not changed.{note}",
        sys_back,
        parse_mode=None,
    )


@Client.on_callback_query(filters.regex(r"^admin_restore_cancel$") & filters.user(ADMIN_ID))
async def cancel_config_restore(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback)
    await local_state.delete("admin-restore-confirm", callback.from_user.id)
    await nav(callback, "Config restore cancelled.", screen([], back=SYSTEM), parse_mode=None)


# ── CLOSE PANEL ───────────────────────────────────────────────────────────────


@Client.on_callback_query(filters.regex(r"^close_data$") & filters.user(ADMIN_ID))
async def close_callback(client: Client, callback: CallbackQuery):
    await answer_callback_safely(callback)
    await _leave_prompt(client, callback.from_user.id)
    try:
        await callback.message.delete()
    except Exception:
        pass
