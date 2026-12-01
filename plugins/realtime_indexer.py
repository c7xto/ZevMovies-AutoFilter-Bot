import re
import random
import asyncio
import logging
from pyrogram import Client
from pyrogram.types import InlineKeyboardButton
from plugins.mobile_ui import MobileInlineKeyboardMarkup as InlineKeyboardMarkup
from pyrogram.enums import ParseMode
from database.db import db
from pyrogram.errors import FloodWait, InputUserDeactivated, UserIsBlocked
from plugins.telegram_retry import BACKGROUND_RETRY, telegram_call
from plugins import ui_text
from database.search_text import primary_search_identity
from utils import _html

logger = logging.getLogger(__name__)

# ── DURABLE POST QUEUE ────────────────────────────────────────────────────────
async def run_notification_worker(client: Client):
    """Existing opt-in request notifications; public posts use live_library."""
    while True:
        job = None
        try:
            job = await db.claim_due_notification(kind="request_fulfillment")
            if not job:
                await asyncio.sleep(3)
                continue
            payload = job.get("payload", {})
            file_name = payload.get("file_name") or job.get("file_name", "")
            await _fulfill_matching_requests(client, file_name)
            await db.complete_announcement(job["_id"], job.get("revision"))
        except asyncio.CancelledError:
            raise
        except FloodWait as exc:
            if job:
                await db.retry_announcement(
                    job["_id"],
                    max(5, exc.value) + random.uniform(0.0, 2.0),
                    job.get("revision"),
                )
        except Exception as e:
            logger.error("Post queue worker error: %s", e)
            if job:
                delay = min(3600, 30 * (2 ** min(job.get("attempts", 1), 7)))
                await db.retry_announcement(job["_id"], delay, job.get("revision"))
        await asyncio.sleep(3)


# Source arrivals are captured durably by the readiness gate. The dedicated
# live_library worker performs indexing and smart release aggregation.



async def _fulfill_matching_requests(client, file_name: str):
    """
    After a new file is indexed, check pending movie requests for matches.
    If found, notify the user automatically and remove the fulfilled request.
    This runs entirely in the background — any failure is silent and safe.
    """
    try:
        safe_name = re.sub(r"[^a-zA-Z0-9]", "_", file_name)[:45]
        matched = False
        transient_failure = None
        requesters = set()
        async for match in db.iter_matching_requests(file_name):
            matched = True
            user_id = match["user_id"]
            requesters.add(user_id)
            movie_name = match["movie_name"]
            try:
                notify_text = (
                    "🎉 <b>Great News!</b>\n\n"
                    f"The movie you requested — <b>{_html(movie_name)}</b> — "
                    "has just been uploaded to our database!\n\n"
                    "👇 Tap below to fetch it instantly."
                )
                markup = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "🔍 Get It Now",
                                url=f"https://t.me/{client.me.username}?start=search_{safe_name}",
                            )
                        ]
                    ]
                )
                await telegram_call(
                    lambda: client.send_message(
                        chat_id=user_id,
                        text=notify_text,
                        reply_markup=markup,
                        parse_mode=ParseMode.HTML,
                    ),
                    route="request_auto_fulfillment",
                    policy=BACKGROUND_RETRY,
                    retry_safe=True,
                    idempotency_key=f"request:{user_id}:{movie_name.casefold()}",
                )
                await db.delete_pending_request(user_id, movie_name)
                logger.info("Auto-fulfilled request user_id=%s movie=%r", user_id, movie_name)
            except (InputUserDeactivated, UserIsBlocked):
                await db.delete_user(user_id)
                await db.delete_pending_request(user_id, movie_name)
                logger.info(f"User {user_id} blocked/deactivated — cleaned up")
            except FloodWait:
                raise
            except Exception as e:
                logger.warning(f"Could not notify user {user_id} for request '{movie_name}': {e}")
                transient_failure = e
        await _tell_missed_searchers(client, file_name, requesters)
        if not matched:
            return
        if transient_failure is not None:
            raise RuntimeError("One or more request notifications failed") from transient_failure
    except FloodWait:
        raise
    except Exception as e:
        logger.warning(f"Request fulfillment check failed for '{file_name}': {e}")
        raise


def _library_lines(files, title, limit=6):
    """Short "quality · size" list of this title's files, smallest first."""
    from plugins.filter import _button_size, _file_quality

    seen = {}
    for file_doc in sorted(files, key=lambda f: int(f.get("file_size", 0) or 0)):
        name = file_doc.get("file_name", "")
        if primary_search_identity(name) != title:
            continue
        quality, size = _file_quality(name), _button_size(file_doc)
        seen.setdefault((quality, size), size if quality == "Other" else f"{quality} · {size}")
    lines = [f"• {label}" for label in list(seen.values())[:limit]]
    if len(seen) > limit:
        lines.append(f"…and {len(seen) - limit} more")
    return lines


async def _tell_missed_searchers(client, file_name, skip):
    """One card for each person whose earlier search for this title found
    nothing; they are then forgotten for it. ``skip`` were told as requesters."""
    title = primary_search_identity(file_name)
    told = set(skip)  # also when two of a person's searches match this title
    for missed in await db.missed_searchers_for(file_name):
        query, text, markup = missed["query"], None, None
        for user_id in missed["user_ids"]:
            if user_id not in told:
                told.add(user_id)
                if text is None:  # the library is read once, when the first card goes
                    try:
                        page = await db.get_search_page(query, max_results=40)
                        lines = _library_lines(page.get("results") or [], title)
                    except Exception as e:
                        logger.warning("Could not list the files for %r: %s", query, e)
                        lines = []
                    text = (
                        f"🎬 <b>{_html(query)}</b> is now available!\n"
                        "You searched for it earlier.\n\n"
                        + ("\n".join(lines) + "\n\n" if lines else "")
                        + "👇 Tap below to get it."
                    )
                    markup = InlineKeyboardMarkup(
                        [
                            [
                                InlineKeyboardButton(
                                    "🔍 Get it",
                                    url=ui_text.poster_search_url(client.me.username, query),
                                )
                            ]
                        ]
                    )
                try:
                    await telegram_call(
                        lambda: client.send_message(
                            chat_id=user_id,
                            text=text,
                            reply_markup=markup,
                            parse_mode=ParseMode.HTML,
                        ),
                        route="missed_search_notice",
                        policy=BACKGROUND_RETRY,
                        retry_safe=True,
                        idempotency_key=f"missed:{user_id}:{missed['key']}",
                    )
                    logger.info("Told user_id=%s that %r is available", user_id, query)
                except (InputUserDeactivated, UserIsBlocked):
                    await db.delete_user(user_id)
                except FloodWait:
                    raise
                except Exception as e:
                    # Sent at most once: someone who never opened the bot cannot be reached.
                    logger.warning("Could not tell user %s that %r is available: %s", user_id, query, e)
            await db.forget_missed_searcher(missed["key"], user_id)
