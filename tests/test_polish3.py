"""Polish 3: start caption, release posts, toasts, card(), delete-warning edit."""

from plugins import ui_text as u
from plugins.start import _build_start_ui


# ── A. Start message ──────────────────────────────────────────────────────
def test_start_text_layout():
    text = u.start_text("Alex", 1_130_509)
    lines = text.split("\n")
    assert lines[0] == f"🌟 <b>{u.bold('Welcome')} Alex,</b>"
    assert lines[1].startswith("🎬 <b>") and u.bold("Movie Hub") in lines[1]
    assert lines[2] == "" and lines[3] == u.BOX_TOP and lines[8] == u.BOX_BOTTOM and lines[9] == ""
    assert [line[0] for line in lines[4:8]] == ["🔎", "🌐", "📥", "📚"]
    assert lines[7] == "📚 " + u.sans("1,130,509") + " " + u.sans("files ready")
    assert "<code>Leo 2023</code>" in lines[10]
    assert lines[11] == u.START_RULE and lines[12].startswith("🚀 Powered by")
    assert len(lines) == 13


def test_start_text_malayalam_same_structure_and_escapes_name():
    text = u.start_text("<x>", 42, "ml")
    lines = text.split("\n")
    assert len(lines) == 13 and lines[3] == u.BOX_TOP and lines[8] == u.BOX_BOTTOM
    assert [line[0] for line in lines[4:8]] == ["🔎", "🌐", "📥", "📚"]
    assert "<code>Leo 2023</code>" in text
    assert "&lt;x&gt;" in lines[0] and "<x>" not in text
    assert lines[7].startswith("📚 " + u.sans("42") + " ")


def test_start_ui_default_has_no_onboarding_and_custom_welcome_still_wins():
    default, _ = _build_start_ui({}, "M", 10, "Bot", "", "", is_new=True, first_name="Ann")
    assert default == u.start_text("Ann", 10) and "<blockquote>" not in default
    ml, _ = _build_start_ui({}, "M", 10, "Bot", "", "", first_name="Ann", lang="ml")
    assert ml == u.start_text("Ann", 10, "ml")
    custom, _ = _build_start_ui(
        {"welcome_text": "Hi {first_name}, {total_files:,} files"}, "M", 1000, "Bot", "", "",
        is_new=True, first_name="Ann",
    )
    assert custom.startswith("Hi Ann, 1,000 files") and "<blockquote>" in custom
    assert len(default) <= 1024 and len(ml) <= 1024


# ── B. New-release channel posts ──────────────────────────────────────────
def _release_post(**meta):
    base = {"title": "Leo", "year": "2023", "rating": 7.4, "genres": ["Action", "Thriller"],
            "overview": "A cafe owner is pulled into a war."}
    base.update(meta)
    return {"_id": "k" * 32, "metadata": base, "season": None}


def test_release_caption_full_template():
    from plugins import live_library

    summary = {"languages": ["Malayalam", "Tamil"], "qualities": ["480p", "720p", "1080p"]}
    lines = live_library.release_caption(_release_post(), summary).split("\n")
    assert lines == [
        f"🎬 <b>{u.bold('Leo (2023)')}</b>",
        u.RULE,
        "⭐ TMDB 7.4 · 🎭 Action, Thriller",
        "🔊 Languages: Malayalam, Tamil",
        "💿 Qualities: 1080p · 720p · 480p",
        u.RULE,
        "<blockquote expandable>📖 A cafe owner is pulled into a war.</blockquote>",
        "#Action #Thriller #Malayalam #Tamil",
    ]


def test_release_caption_omits_missing_lines_and_never_invents():
    text = u.poster_caption("Leo", None)
    assert text == f"🎬 <b>{u.bold('Leo')}</b>"
    only_genre = u.poster_caption("Leo", "2023", genres=["Science Fiction"], rating=0)
    assert "TMDB" not in only_genre and "🎭 Science Fiction" in only_genre
    assert "#ScienceFiction" in only_genre and "Languages" not in only_genre
    assert "Qualities" not in only_genre and "blockquote" not in only_genre
    rating_only = u.poster_caption("Leo", "2023", rating=6.25)
    assert "⭐ TMDB 6.2" in rating_only.split("\n")[2] and "🎭" not in rating_only
    story_only = u.poster_caption("Leo", "2023", overview="Plot.").split("\n")
    assert story_only == [f"🎬 <b>{u.bold('Leo (2023)')}</b>", u.RULE,
                          "<blockquote expandable>📖 Plot.</blockquote>"]


def test_release_caption_series_title_and_escaping():
    text = u.poster_caption("A&B <x>", "2020", ["Hindi"], season=2, overview="<b>x</b>")
    assert text.startswith(f"🎬 <b>{u.bold('A&amp;B &lt;x&gt; · Season 2')}</b>")
    assert "(2020)" not in text and "&lt;b&gt;x&lt;/b&gt;" in text


def test_release_caption_trims_overview_to_1024():
    long = ("word & more " * 400).strip()
    text = u.poster_caption(
        "T" * 100, "2024", ["Malayalam", "Tamil", "Hindi", "English", "Multi Audio"],
        rating=8, genres=["Action", "Adventure", "Science Fiction"],
        qualities=["4K", "1080p", "720p", "480p", "WEB-DL", "HD Rip"], overview=long,
    )
    assert u.tg_len(text) <= u.CAPTION_LIMIT and len(text) <= u.CAPTION_LIMIT
    story = text.split("<blockquote expandable>📖 ")[1].split("</blockquote>")[0]
    assert story.endswith("…") and "&amp;" in story and not story.endswith("&…")
    assert text.endswith("#Malayalam #Tamil #Hindi #English #MultiAudio")


def test_release_edit_rebuilds_same_caption():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from plugins import live_library

    summary = {"languages": ["Tamil"], "qualities": ["720p"], "episodes": [], "count": 2}
    post = {**_release_post(), "destination": -100, "message_id": 5, "photo": True,
            "caption_hash": "old", "claim": "c"}
    persistence = SimpleNamespace(summary=AsyncMock(return_value=summary), published=AsyncMock())
    client = SimpleNamespace(me=SimpleNamespace(username="Bot"), edit_message_caption=AsyncMock())
    asyncio.run(live_library.publish_release(client, post, persistence))
    caption = client.edit_message_caption.await_args.kwargs["caption"]
    assert caption == live_library.release_caption(post, summary)
    assert "💿 Qualities: 720p" in caption


# ── C. Toasts: exempted callbacks are answered exactly once on every path ──
import itertools  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest.mock import AsyncMock  # noqa: E402

import pytest  # noqa: E402

from plugins import filter as flt  # noqa: E402

_ids = itertools.count()


def _cb(data, chat_type="private"):
    message = SimpleNamespace(
        chat=SimpleNamespace(id=5, type=chat_type), id=9,
        reply_text=AsyncMock(), edit_text=AsyncMock(), delete=AsyncMock(),
    )
    return SimpleNamespace(id=f"cb{next(_ids)}", data=data, from_user=SimpleNamespace(id=7),
                           message=message, answer=AsyncMock(), stop_propagation=lambda: None)


def _answers(callback):
    return [(c.args[0] if c.args else None) for c in callback.answer.await_args_list]


@pytest.mark.parametrize("data", ["page#s#1#9", "rf#s#l#Tamil", "sendfile#a#s", "sendall#s#3",
                                  "vgate_check#a", "grppage#s#1"])
async def test_gate_leaves_toast_callbacks_to_their_handler_only_when_ready(monkeypatch, data):
    from plugins import readiness

    monkeypatch.setattr(readiness, "is_ready", lambda: True)
    ready = _cb(data)
    await readiness.readiness_callback_gate(None, ready)
    ready.answer.assert_not_awaited()
    monkeypatch.setattr(readiness, "is_ready", lambda: False)
    starting = _cb(data)
    await readiness.readiness_callback_gate(None, starting)
    assert starting.answer.await_count == 1  # the gate still answers while not ready


async def test_gate_still_pre_answers_other_callbacks(monkeypatch):
    from plugins import readiness

    monkeypatch.setattr(readiness, "is_ready", lambda: True)
    for data in ("relmore#s", "help_menu", "pagex", "sendfile"):
        callback = _cb(data)
        await readiness.readiness_callback_gate(None, callback)
        assert _answers(callback) == [None]


def _allow(monkeypatch, module, allowed=True):
    monkeypatch.setattr(module, "enforce_user_action", AsyncMock(
        return_value=SimpleNamespace(allowed=allowed, config={})))


@pytest.mark.parametrize("path", ["malformed", "denied", "expired", "other_user", "ok", "legacy"])
async def test_page_tap_answers_once(monkeypatch, path):
    _allow(monkeypatch, flt, path != "denied")
    session = None if path == "expired" else {"user_id": 99 if path == "other_user" else 7, "results": []}
    monkeypatch.setattr(flt.db, "get_search", AsyncMock(return_value=session), raising=False)
    render = AsyncMock()
    monkeypatch.setattr(flt, "_render_results_view", render)
    data = {"malformed": "page#s#x", "legacy": "page#s#1"}.get(path, "page#s#1#9")
    callback = _cb(data)
    await flt.handle_pagination(None, callback)
    expected = {"malformed": None, "legacy": "Page 2"}.get(path, "Page 2 of 9")
    assert _answers(callback) == [expected]
    assert render.await_count == (1 if path in ("ok", "legacy") else 0)


@pytest.mark.parametrize("data,toast", [
    ("rf#s#l#Tamil", "Filter: Tamil"), ("rf#s#l#*", "All languages"),
    ("rf#s#q#720p", "Quality: 720p"), ("rf#s#q#*", "All qualities"),
    ("rf#s#l#Klingon", None), ("rf#s#x#Tamil", None), ("rf#s#l", None),
])
async def test_filter_tap_answers_once_with_toast(monkeypatch, data, toast):
    _allow(monkeypatch, flt)
    session = {"user_id": 7, "results": []}
    monkeypatch.setattr(flt.db, "get_search", AsyncMock(return_value=session), raising=False)
    monkeypatch.setattr(flt.db, "save_search", AsyncMock(), raising=False)
    monkeypatch.setattr(flt, "_render_results_view", AsyncMock())
    callback = _cb(data)
    await flt.handle_result_filter(None, callback)
    assert _answers(callback) == [toast]


@pytest.mark.parametrize("path", ["denied", "expired", "other_user"])
async def test_filter_tap_failure_paths_answer_once(monkeypatch, path):
    _allow(monkeypatch, flt, path != "denied")
    session = None if path == "expired" else {"user_id": 99, "results": []}
    monkeypatch.setattr(flt.db, "get_search", AsyncMock(return_value=session), raising=False)
    callback = _cb("rf#s#q#480p")
    await flt.handle_result_filter(None, callback)
    assert _answers(callback) == ["Quality: 480p"]


@pytest.mark.parametrize("path", ["missing", "expired", "gated", "denied", "ok"])
async def test_file_press_answers_once(monkeypatch, path):
    _allow(monkeypatch, flt, path != "denied")
    file_data = None if path == "missing" else {"file_id": "F", "file_name": "x"}
    monkeypatch.setattr(flt.db, "get_file", AsyncMock(return_value=file_data), raising=False)
    monkeypatch.setattr(flt.db, "get_search", AsyncMock(return_value=None if path == "expired" else {"results": []}),
                        raising=False)
    monkeypatch.setattr(flt, "send_request_expired", AsyncMock())
    monkeypatch.setattr(flt, "check_verification_gates", AsyncMock(return_value=path != "gated"))
    deliver = AsyncMock()
    monkeypatch.setattr(flt, "deliver_cached_file", deliver)
    callback = _cb("sendfile#abc#s")
    await flt.send_movie_file(SimpleNamespace(me=SimpleNamespace(username="b")), callback)
    assert _answers(callback) == ["📥 Getting your file…"]
    assert deliver.await_count == (1 if path == "ok" else 0)


@pytest.mark.parametrize("path", ["cooldown", "denied", "expired", "ok", "legacy"])
async def test_send_all_answers_once(monkeypatch, path):
    from database.local_state import LocalState

    state = LocalState()
    if path == "cooldown":
        await state.cooldown("sendall", 7, 120)
    monkeypatch.setattr(flt, "local_state", state)
    _allow(monkeypatch, flt, path != "denied")
    monkeypatch.setattr(flt.db, "get_search", AsyncMock(return_value=None), raising=False)
    callback = _cb("sendall#s" if path == "legacy" else "sendall#s#3")
    await flt.send_all_episodes(None, callback)
    answers = _answers(callback)
    assert len(answers) == 1
    if path == "cooldown":
        assert "Please wait" in answers[0] and callback.answer.await_args.kwargs["show_alert"]
    else:
        assert answers == ["📦 Getting your episodes…" if path == "legacy" else "📦 Getting 3 episodes…"]


def test_send_all_button_carries_episode_count():
    results = [{"_id": str(i), "file_name": f"Show S01E0{i} 720p", "file_size": 1} for i in range(1, 4)]
    rows, *_ = flt._build_dm_rows({"results": results, "query": "show s01"}, "sid", 0)
    data = [b.callback_data for row in rows for b in row if b.text == u.BTN_SEND_ALL]
    assert data == ["sendall#sid#3"]


@pytest.mark.parametrize("path", ["denied", "indeterminate"])
async def test_try_again_answers_once(monkeypatch, path):
    from plugins import req_fsub
    from verification import VerificationStatus

    _allow(monkeypatch, req_fsub, path != "denied")
    evaluation = SimpleNamespace(result=SimpleNamespace(status=VerificationStatus.INDETERMINATE), missing=[])
    monkeypatch.setattr(req_fsub, "_collect_outstanding_gates", AsyncMock(return_value=evaluation))
    monkeypatch.setattr(req_fsub, "verification_unavailable_message", lambda *_: "x")
    callback = _cb("vgate_check#abc")
    await req_fsub.vgate_check_callback(None, callback)
    assert _answers(callback) == ["Checking…"]


async def test_group_page_success_answers_once_with_toast(monkeypatch):
    from plugins import group_connect

    _allow(monkeypatch, group_connect)
    session = {"user_id": 7, "results": [{"_id": str(i)} for i in range(25)], "query": "q"}
    monkeypatch.setattr(group_connect.db, "get_search", AsyncMock(return_value=session), raising=False)
    monkeypatch.setattr(group_connect, "_build_caption", lambda *a, **k: "c")
    monkeypatch.setattr(group_connect, "_build_group_buttons", lambda *a, **k: [])
    monkeypatch.setattr(group_connect, "telegram_call", AsyncMock())
    callback = _cb("grppage#s#1#3", chat_type="supergroup")
    await group_connect.handle_group_pagination(SimpleNamespace(me=SimpleNamespace(username="b")), callback)
    assert _answers(callback) == ["Page 2 of 3"]


# ── D. card() template ────────────────────────────────────────────────────
def test_card_layout_with_and_without_footer():
    assert u.card("🔒 Join now", ["👇 a", "", "📥 b"]) == (
        f"🔒 <b>{u.bold('Join now')}</b>\n{u.RULE}\n👇 a\n📥 b"
    )
    assert u.card("⌛ Late", ["🔁 x"], "💬 <i>f</i>") == (
        f"⌛ <b>{u.bold('Late')}</b>\n{u.RULE}\n🔁 x\n{u.RULE}\n💬 <i>f</i>"
    )
    assert u.card("Plain title", ["• x"]).startswith(f"<b>{u.bold('Plain title')}</b>\n")


def _is_card(text, title):
    lines = text.split("\n")
    return lines[0].endswith(f"<b>{u.bold(title)}</b>") and lines[1] == u.RULE


def test_card_applied_to_user_notices_keeping_wording():
    cases = {
        "How to search": u.search_guide_text(),
        "How to find your movie": u.search_guide_text("ml"),
        "No Results": u.no_results_text("leo"),
        "ഫലങ്ങളൊന്നും ലഭിച്ചില്ല": u.no_results_text("leo", "ml"),
        "Request sent": u.request_sent_text("Leo"),
        "Join to get your file": u.force_join_text(),
        "Join request not found": u.join_request_not_found_text(),
        "Your requested file has been deleted!": u.file_deleted_text(),
        "Request expired": u.request_expired_text(),
        "Still missing 2 channel(s)": u.join_channels_text(2, still=True),
    }
    for title, text in cases.items():
        assert _is_card(text, title), title
        assert u.tg_len(text) <= 1024, title  # help is a caption under the banner
        body = text.split("\n")[2:]
        # emoji-led (keycaps like 1️⃣ start with an ASCII digit + U+FE0F)
        assert all(not line[0].isascii() or line[1:2] == "️" for line in body), title
    assert _is_card(u.join_then_try_again_text(), "Join to get your file")
    assert "Not found? Use the Request button and we will add it." in u.search_guide_text()
    assert "<code>Leo Malayalam 1080p</code>" in u.search_guide_text("ml")
    assert "&lt;b&gt;" in u.request_sent_text("<b>") and "has been sent to the admins" in u.request_sent_text("x")
    assert "<code>&lt;q&gt;</code>" in u.no_results_text("<q>", "ml")
    assert "Tap <b>GET FILE</b> below to receive it again." in u.file_deleted_text()


# ── E. Delete warning becomes the GET FILE message in place ───────────────
from pyrogram.errors import MessageIdInvalid, MessageNotModified  # noqa: E402

from plugins import health_monitor  # noqa: E402


def _worker(monkeypatch, edit_error=None, delete_error=None):
    database = SimpleNamespace(complete_deletion=AsyncMock(), retry_deletion=AsyncMock(),
                               dead_letter_deletion=AsyncMock(return_value="d"))
    client = SimpleNamespace(
        me=SimpleNamespace(username="hubbot"),
        delete_messages=AsyncMock(side_effect=delete_error),
        edit_message_text=AsyncMock(side_effect=edit_error),
        send_message=AsyncMock(),
    )

    async def call(fn, **_):
        return await fn()

    monkeypatch.setattr(health_monitor, "db", database)
    monkeypatch.setattr(health_monitor, "telegram_call", call)
    return database, client


_EDIT_JOB = {"_id": "j", "chat_id": 5, "message_id": 10,
             "followup": {"kind": "get_file", "file_ref": "abc", "edit_message_id": 11}}


async def test_deletion_deletes_only_the_file_and_edits_the_warning(monkeypatch):
    database, client = _worker(monkeypatch)
    assert await health_monitor.process_deletion_job(client, dict(_EDIT_JOB)) == "completed"
    client.delete_messages.assert_awaited_once_with(5, 10)  # the warning is kept
    database.complete_deletion.assert_awaited_once_with("j")
    args, kwargs = client.edit_message_text.await_args
    assert args == (5, 11, u.file_deleted_text())
    button = kwargs["reply_markup"].inline_keyboard[0][0]
    assert (button.text, button.url) == (u.BTN_GET_FILE, "https://t.me/hubbot?start=file_abc")
    assert button.style is None or "DEFAULT" in str(button.style)  # plain style
    client.send_message.assert_not_awaited()


async def test_failed_edit_falls_back_to_one_new_message(monkeypatch):
    database, client = _worker(monkeypatch, edit_error=MessageIdInvalid())
    assert await health_monitor.process_deletion_job(client, dict(_EDIT_JOB)) == "completed"
    assert [c.args for c in client.delete_messages.await_args_list] == [(5, 10), (5, 11)]
    client.send_message.assert_awaited_once()
    args, kwargs = client.send_message.await_args
    assert args == (5, u.file_deleted_text())
    assert kwargs["reply_markup"].inline_keyboard[0][0].url == "https://t.me/hubbot?start=file_abc"


async def test_not_modified_edit_is_not_sent_again(monkeypatch):
    _, client = _worker(monkeypatch, edit_error=MessageNotModified())
    await health_monitor.process_deletion_job(client, dict(_EDIT_JOB))
    client.send_message.assert_not_awaited()


async def test_file_already_gone_still_edits_warning_once(monkeypatch):
    database, client = _worker(monkeypatch, delete_error=MessageIdInvalid())
    assert await health_monitor.process_deletion_job(client, dict(_EDIT_JOB)) == "completed_absent"
    client.edit_message_text.assert_awaited_once()
    client.send_message.assert_not_awaited()


async def test_retried_deletion_does_not_edit_or_send_until_done(monkeypatch):
    database, client = _worker(monkeypatch, delete_error=TimeoutError())
    assert await health_monitor.process_deletion_job(client, dict(_EDIT_JOB)) == "retry_scheduled"
    client.edit_message_text.assert_not_awaited()
    client.send_message.assert_not_awaited()
    database.complete_deletion.assert_not_awaited()


async def test_batch_files_schedule_no_followup_and_legacy_jobs_unchanged(monkeypatch):
    schedule = AsyncMock()
    monkeypatch.setattr(flt.db, "schedule_deletion", schedule, raising=False)
    sent = SimpleNamespace(id=10, chat=SimpleNamespace(id=5))
    await flt._auto_delete_file(sent, "x", "bot", 60, warning_msg=None, file_obj_id=None)
    assert schedule.await_args.kwargs == {"extra_message_ids": None, "followup": None}
    # A job persisted before this change (warning in extras, no edit id) still sends.
    _, client = _worker(monkeypatch)
    legacy = {"_id": "j", "chat_id": 5, "message_id": 10, "extra_message_ids": [11],
              "followup": {"kind": "get_file", "file_ref": "abc"}}
    await health_monitor.process_deletion_job(client, legacy)
    client.delete_messages.assert_awaited_once_with(5, [10, 11])
    client.edit_message_text.assert_not_awaited()
    client.send_message.assert_awaited_once()


async def test_edit_target_survives_dead_letter_retry():
    from database.db import Database

    letters = SimpleNamespace(update_one=AsyncMock(), find_one=AsyncMock(), delete_one=AsyncMock())
    col = SimpleNamespace(update_one=AsyncMock(), delete_one=AsyncMock())
    database = Database.__new__(Database)
    database.deletion_col, database.deletion_dead_letter_col = col, letters
    await database.dead_letter_deletion(dict(_EDIT_JOB), TimeoutError("x"), False)
    stored = letters.update_one.await_args.args[1]["$set"]
    assert stored["followup"]["edit_message_id"] == 11
    from bson import ObjectId

    letters.find_one.return_value = {"_id": ObjectId(), **stored}
    assert await database.retry_dead_letter_deletion(str(letters.find_one.return_value["_id"]))
    assert col.update_one.await_args.args[1]["$set"]["followup"]["edit_message_id"] == 11
