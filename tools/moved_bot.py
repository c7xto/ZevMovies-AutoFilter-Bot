"""Stand-alone "we moved" notice for the OLD bot after the switch to a new bot.

    python tools/moved_bot.py               # answer the old bot's chats with the move notice
    python tools/moved_bot.py --broadcast   # send the announcement once to every known user/group
    python tools/moved_bot.py --dry-run     # only count the broadcast recipients

With MOVED_REMIND_HOURS set (e.g. 2), the notice bot also re-sends the
announcement every N hours to each chat that has not moved yet: users the new
bot has recorded on /start and groups that already have the new bot are skipped,
the previous reminder is deleted first, and blocked chats are dropped.

Reads OLD_BOT_TOKEN, API_ID and API_HASH from the environment / .env (the token
is never printed). NEW_BOT_USERNAME (required, without @) names the new bot and
NEW_BOT_NAME (optional) is its display name in the announcement; BOT_NAME is the
brand, as everywhere else in the project.
The session file lives in the runtime folder as ``moved-<old bot id>.session``.
No other bot features run here; the database is only read (users and groups).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Python 3.13+: register a loop before Pyrogram is imported (as bot.py does).
try:
    asyncio.get_running_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import Client, filters, idle  # noqa: E402
from pyrogram.enums import ChatAction, ParseMode  # noqa: E402
from pyrogram.errors import (  # noqa: E402
    ChannelPrivate,
    ChatWriteForbidden,
    FloodWait,
    InputUserDeactivated,
    InternalServerError,
    PeerIdInvalid,
    RPCError,
    UserDeactivated,
    UserDeactivatedBan,
    UserIsBlocked,
    UserNotParticipant,
)
from pyrogram.handlers import MessageHandler  # noqa: E402
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions  # noqa: E402

from plugins.process_lock import bot_id_from_token, prepare_private_runtime_dir  # noqa: E402

logger = logging.getLogger("moved_bot")

GROUP_COOLDOWN_SECONDS = 6 * 3600
GROUP_REPLY_TTL_SECONDS = 10 * 60
SEND_INTERVAL_SECONDS = 1 / 20  # at most ~20 messages per second
MAX_FLOOD_RETRIES = 5
PROGRESS_FILE = "moved_broadcast_progress.jsonl"
# Outcomes that are final: a re-run does not send to these chats again.
# "uncertain" (timeout / server error: the message may have arrived) is
# skipped too, unless --retry-uncertain is given.
FINAL_OUTCOMES = {"sent", "blocked", "unreachable"}
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
BLOCKED_ERRORS = (
    UserIsBlocked,
    InputUserDeactivated,
    UserDeactivated,
    UserDeactivatedBan,
    ChatWriteForbidden,
    ChannelPrivate,
)

ANNOUNCEMENT = (
    "📢 <b>{brand} is moving to a new bot!</b>\n\n"
    "@{old} will shut down soon. Our new home is <b>{name}</b> 👉 @{new}\n\n"
    "✅ Same movies and series, same search, new look\n\n"
    "👥 <b>Group admins:</b> please add it to your group as admin, so searches keep working."
)


class NewBot:
    """The new bot, from NEW_BOT_USERNAME / NEW_BOT_NAME (no built-in default)."""

    def __init__(self, username: str, name: str = ""):
        self.username = username.strip().lstrip("@")
        self.name = name.strip() or self.username

    @classmethod
    def from_env(cls) -> "NewBot":
        username = os.getenv("NEW_BOT_USERNAME", "")
        if not username.strip().lstrip("@"):
            raise SystemExit("NEW_BOT_USERNAME is not set (add the new bot's username, without @, to .env)")
        return cls(username, os.getenv("NEW_BOT_NAME", ""))


def brand() -> str:
    return os.getenv("BOT_NAME", "").strip() or "Zev Movies"


def announcement(old: str, new: NewBot) -> str:
    return ANNOUNCEMENT.format(brand=brand(), old=old, new=new.username, name=new.name)


def moved_markup(new: NewBot) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🚀 Open {new.name}", url=f"https://t.me/{new.username}?start=moved")],
        [InlineKeyboardButton("➕ Add to your group", url=f"https://t.me/{new.username}?startgroup=true")],
    ])


class GroupCooldown:
    """At most one notice per group per ``seconds``."""

    def __init__(self, seconds: float = GROUP_COOLDOWN_SECONDS):
        self.seconds = seconds
        self._last: dict[int, float] = {}

    def allow(self, chat_id: int, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        last = self._last.get(chat_id)
        if last is not None and now - last < self.seconds:
            return False
        self._last[chat_id] = now
        return True


class MovedNotice:
    """The two message handlers of the notice bot."""

    def __init__(self, new: NewBot, cooldown: GroupCooldown | None = None,
                 reply_ttl: float = GROUP_REPLY_TTL_SECONDS, sleep=asyncio.sleep):
        self.new = new
        self.cooldown = cooldown or GroupCooldown()
        self.reply_ttl = reply_ttl
        self.sleep = sleep
        self._tasks: set[asyncio.Task] = set()

    async def _reply(self, client, message):
        return await message.reply_text(
            announcement(client.me.username, self.new),
            parse_mode=ParseMode.HTML,
            reply_markup=moved_markup(self.new),
            link_preview_options=NO_PREVIEW,
        )

    async def private(self, client, message):
        try:
            await self._reply(client, message)
        except Exception as error:
            logger.info("private notice failed error_type=%s", type(error).__name__)

    async def group(self, client, message):
        if not self.cooldown.allow(message.chat.id):
            return
        try:
            sent = await self._reply(client, message)
        except Exception as error:
            logger.info("group notice failed error_type=%s", type(error).__name__)
            return
        task = asyncio.create_task(self._delete_later(sent))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _delete_later(self, sent):
        await self.sleep(self.reply_ttl)
        try:
            await sent.delete()
        except Exception as error:
            logger.info("group notice delete failed error_type=%s", type(error).__name__)


def register_handlers(client, notice: MovedNotice) -> None:
    client.add_handler(MessageHandler(notice.private, filters.private))
    # A search in a group is any plain text that is not a command.
    client.add_handler(MessageHandler(
        notice.group, filters.group & filters.text & ~filters.regex(r"^/") & ~filters.bot
    ))


def build_client(token: str, runtime_dir: Path, *, broadcast: bool = False) -> Client:
    """The notice bot and --broadcast use separate session files, so both can
    run at the same time without sharing one auth key / SQLite file."""
    api_id = os.getenv("API_ID")
    api_hash = os.getenv("API_HASH")
    if not api_id or not api_hash:
        raise SystemExit("API_ID and API_HASH must be set")
    return Client(
        name=f"moved-{bot_id_from_token(token)}" + ("-broadcast" if broadcast else ""),
        api_id=int(api_id),
        api_hash=api_hash,
        bot_token=token,
        workdir=str(runtime_dir),
        sleep_threshold=0,  # FloodWait is handled here, not slept silently
        no_updates=broadcast,  # the broadcast session never takes the notice bot's updates
    )


# ── broadcast ────────────────────────────────────────────────────────────────

def load_progress(path: Path) -> dict[int, str]:
    done: dict[int, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                done[int(row["id"])] = str(row["r"])
            except (ValueError, KeyError, TypeError):
                continue  # a line cut short by an interruption
    return done


async def collect_recipients(database) -> tuple[list[int], list[int]]:
    """User and group ids from the project's database (read-only), banned excluded."""
    banned = set(await database.get_banned_users())
    users = [uid async for uid in database.iter_user_ids_after() if uid not in banned]
    groups = [gid async for gid in database.iter_broadcast_groups_after()]
    return users, groups


async def send_one(client, chat_id: int, text: str, markup, sleep=asyncio.sleep) -> str:
    for _ in range(MAX_FLOOD_RETRIES):
        try:
            await client.send_message(
                chat_id, text, parse_mode=ParseMode.HTML,
                reply_markup=markup, link_preview_options=NO_PREVIEW,
            )
            return "sent"
        except FloodWait as wait:
            await sleep(float(wait.value or 1) + 1)
        except BLOCKED_ERRORS:
            return "blocked"
        except PeerIdInvalid:
            return "unreachable"  # the bot cannot address this chat: permanent skip
        except InternalServerError as error:
            logger.info("broadcast send uncertain error_type=%s", type(error).__name__)
            return "uncertain"
        except RPCError as error:
            logger.info("broadcast send failed error_type=%s", type(error).__name__)
            return "failed"  # Telegram refused it: nothing was delivered
        except Exception as error:
            # Timeout / lost connection: the message may have been delivered.
            logger.info("broadcast send uncertain error_type=%s", type(error).__name__)
            return "uncertain"
    return "failed"


async def broadcast(client, database, runtime_dir: Path, *, old: str, new: NewBot | None,
                    dry_run: bool = False, retry_uncertain: bool = False, sleep=asyncio.sleep) -> dict:
    users, groups = await collect_recipients(database)
    progress_path = Path(runtime_dir) / PROGRESS_FILE
    done = load_progress(progress_path)
    final = FINAL_OUTCOMES if retry_uncertain else FINAL_OUTCOMES | {"uncertain"}
    recipients = [cid for cid in users + groups if done.get(cid) not in final]
    summary = {"users": len(users), "groups": len(groups), "already_done": len(users) + len(groups) - len(recipients),
               "to_send": len(recipients), "sent": 0, "failed": 0, "blocked": 0,
               "unreachable": 0, "uncertain": 0}
    if dry_run:
        return summary
    text, markup = announcement(old, new), moved_markup(new)
    with progress_path.open("a", encoding="utf-8") as progress:
        for index, chat_id in enumerate(recipients, 1):
            outcome = await send_one(client, chat_id, text, markup, sleep=sleep)
            summary[outcome] += 1
            progress.write(json.dumps({"id": chat_id, "r": outcome}) + "\n")
            progress.flush()
            if index % 500 == 0:
                print(f"progress {index}/{len(recipients)} sent={summary['sent']} "
                      f"failed={summary['failed']} blocked={summary['blocked']}", flush=True)
            await sleep(SEND_INTERVAL_SECONDS)
    return summary


def _summary_line(summary: dict) -> str:
    return " ".join(f"{key}={value}" for key, value in summary.items())


# ── entry point ──────────────────────────────────────────────────────────────

async def _serve(token: str, runtime_dir: Path, new: NewBot) -> None:
    client = build_client(token, runtime_dir)
    register_handlers(client, MovedNotice(new))
    await client.start()
    logger.info("moved notice running as @%s -> @%s", client.me.username, new.username)
    hours = float(os.getenv("MOVED_REMIND_HOURS") or 0)
    reminders = None
    if hours > 0:
        from database.db import db

        # A second, update-free session of the new bot asks who has started it.
        new_token = os.getenv("BOT_TOKEN") or ""
        new_client = build_client(new_token, runtime_dir, broadcast=True)
        await new_client.start()
        reminders = asyncio.create_task(remind_loop(
            client, new_client, db, runtime_dir, new, str(bot_id_from_token(new_token)), hours * 3600,
            dry_run=os.getenv("MOVED_REMIND_DRY_RUN") == "1"))
    try:
        await idle()
    finally:
        if reminders:
            reminders.cancel()
            await new_client.stop()
        await client.stop()


# ── reminders until each chat has moved ──────────────────────────────────────

REMIND_STATE_FILE = "moved_reminders.json"


async def moved_users(database, user_ids: list[int], new_bot_id: str) -> set[int]:
    """Users the new bot has recorded (they tapped Start there)."""
    found = database.users_col.find({"_id": {"$in": user_ids}, "bots": str(new_bot_id)}, {"_id": 1})
    return {doc["_id"] async for doc in found}


async def user_started(new_client, user_id: int) -> bool | None:
    """Whether the new bot may write to this user; None when unsure.

    Cancelling a chat action shows the user nothing, but Telegram refuses it
    for users who never started the bot."""
    try:
        await new_client.send_chat_action(user_id, ChatAction.CANCEL)
        return True
    except (PeerIdInvalid, UserIsBlocked):
        return False
    except FloodWait:
        raise
    except Exception as error:
        logger.info("start check unsure error_type=%s", type(error).__name__)
        return None


async def group_has_bot(client, group_id: int, username: str) -> bool | None:
    """Whether the new bot is in the group; None when unsure. Looked up by
    username: the old bot's session does not know the new bot's id."""
    try:
        member = await client.get_chat_member(group_id, username)
    except UserNotParticipant:
        return False
    except FloodWait:
        raise
    except Exception as error:
        logger.info("group check unsure error_type=%s", type(error).__name__)
        return None
    return not any(word in str(member.status).upper() for word in ("LEFT", "BANNED"))


REMINDERS_MAX = 10  # per chat, then it is left alone


async def remind_round(client, new_client, database, state: dict, text: str, markup, new: NewBot,
                       new_bot_id: str, *, dry_run: bool = False, save=lambda: None,
                       sleep=asyncio.sleep) -> dict:
    """One reminder to every chat known not to have moved; unsure chats are
    left alone. The previous reminder is deleted first. ``state`` is saved
    after every chat, so an interrupted round continues where it stopped."""
    users, groups = await collect_recipients(database)
    dead = state.setdefault("dead", [])
    last = state.setdefault("last", {})
    handled = state.setdefault("round", [])
    counts = state.setdefault("count", {})  # reminders sent per chat
    known = await moved_users(database, users, new_bot_id)
    group_ids = set(groups)
    summary = {"sent": 0, "moved": 0, "unsure": 0, "dead": 0, "failed": 0, "limit": 0}

    async def handle(chat_id: int) -> str:
        if chat_id in dead:
            return "dead"
        if counts.get(str(chat_id), 0) >= REMINDERS_MAX and not dry_run:
            return "limit"  # the last reminder stays where it is
        if chat_id in known:
            has_moved = True
        elif chat_id in group_ids:
            has_moved = await group_has_bot(client, chat_id, new.username)
        else:
            has_moved = await user_started(new_client, chat_id)
        if has_moved is None:
            return "unsure"
        if dry_run:
            if not has_moved:
                state.setdefault("would_send", []).append(chat_id)
            return "moved" if has_moved else "sent"
        if has_moved and chat_id not in group_ids and chat_id not in known:
            await database.mark_bot_user(chat_id, new_bot_id)
        previous = last.pop(str(chat_id), None)
        if previous:
            try:
                await client.delete_messages(chat_id, previous)
            except Exception:
                pass  # already gone
        if has_moved:
            return "moved"
        try:
            sent = await client.send_message(chat_id, text, parse_mode=ParseMode.HTML,
                                             reply_markup=markup, link_preview_options=NO_PREVIEW)
        except (*BLOCKED_ERRORS, PeerIdInvalid):
            dead.append(chat_id)
            return "dead"
        last[str(chat_id)] = sent.id
        counts[str(chat_id)] = counts.get(str(chat_id), 0) + 1
        return "sent"

    done = set(handled)
    for chat_id in users + groups:
        if chat_id in done and not dry_run:
            continue
        try:
            outcome = await handle(chat_id)
        except FloodWait as wait:
            # Back off and stop; the retry picks up from this chat.
            save()
            await sleep(float(wait.value or 1) + 1)
            raise
        except Exception as error:
            logger.info("reminder failed error_type=%s", type(error).__name__)
            outcome = "failed"
        summary[outcome] += 1
        if not dry_run:
            handled.append(chat_id)
            done.add(chat_id)
            if outcome == "sent" or len(handled) % 25 == 0:
                save()
        if outcome not in ("dead", "unsure", "limit"):
            await sleep(1.0)
    if not dry_run:
        save()
    return summary


async def remind_loop(client, new_client, database, runtime_dir: Path, new: NewBot, new_bot_id: str,
                      interval: float, *, dry_run: bool = False, sleep=asyncio.sleep) -> None:
    path = Path(runtime_dir) / REMIND_STATE_FILE
    text, markup = announcement(client.me.username, new), moved_markup(new)
    while True:
        state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

        def save(state=state):
            part = path.with_suffix(".part")
            part.write_text(json.dumps(state), encoding="utf-8")
            os.replace(part, path)

        wait = state.get("last_round", 0) + interval - time.time()
        if wait > 0 and not dry_run:
            await sleep(wait)
            continue
        try:
            summary = await remind_round(client, new_client, database, state, text, markup, new,
                                         new_bot_id, dry_run=dry_run, save=save, sleep=sleep)
        except Exception as error:
            logger.warning("reminder round interrupted error_type=%s", type(error).__name__)
            await sleep(300)
            continue
        logger.info("reminder round%s: %s", " (dry run)" if dry_run else "", _summary_line(summary))
        if dry_run:
            path.with_name("moved_reminders_dry.json").write_text(
                json.dumps({"summary": summary, "would_send": state.get("would_send", [])}), encoding="utf-8")
            return
        state["last_round"], state["round"] = time.time(), []
        save()


async def _broadcast(token: str | None, runtime_dir: Path, new: NewBot | None, dry_run: bool,
                     retry_uncertain: bool = False) -> dict:
    from database.db import db  # read-only use: users and groups lists

    if dry_run:
        return await broadcast(None, db, runtime_dir, old="", new=new, dry_run=True,
                               retry_uncertain=retry_uncertain)
    client = build_client(token, runtime_dir, broadcast=True)
    await client.start()
    try:
        return await broadcast(client, db, runtime_dir, old=client.me.username, new=new,
                               retry_uncertain=retry_uncertain)
    finally:
        await client.stop()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Move notice for the old bot")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--broadcast", action="store_true", help="send the announcement once to all users and groups")
    mode.add_argument("--dry-run", action="store_true", help="only count the broadcast recipients")
    parser.add_argument("--retry-uncertain", action="store_true",
                        help="also resend to chats whose earlier send timed out (may duplicate)")
    args = parser.parse_args(argv)

    load_dotenv(ROOT / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    from plugins.log_safety import install_log_redaction

    install_log_redaction()
    logging.getLogger("pyrogram").setLevel(logging.WARNING)

    token = os.getenv("OLD_BOT_TOKEN")
    new = None
    if not args.dry_run:
        if not token:
            print("OLD_BOT_TOKEN is not set (add it to .env)")
            return 2
        bot_id_from_token(token)  # fail early on a malformed value; nothing is printed
        try:
            new = NewBot.from_env()
        except SystemExit as missing:
            print(missing)
            return 2
    runtime_dir = prepare_private_runtime_dir(Path(os.getenv("SESSION_WORKDIR") or ROOT / "runtime"))

    if args.broadcast or args.dry_run:
        summary = asyncio.run(_broadcast(token, runtime_dir, new, args.dry_run, args.retry_uncertain))
        print(("dry run: " if args.dry_run else "broadcast done: ") + _summary_line(summary))
        return 0
    asyncio.run(_serve(token, runtime_dir, new))
    return 0


if __name__ == "__main__":
    sys.exit(main())
