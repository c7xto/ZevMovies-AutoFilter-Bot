import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from plugins import req_fsub
from plugins.callbacks import answer_callback_safely
from plugins.group_connect import _file_url_button


def _run(coro):
    return asyncio.run(coro)


def test_group_file_button_is_url_within_start_limit():
    btn = _file_url_button({"_id": "a" * 24, "file_name": "x.mkv", "file_size": 1}, "bot", 3600)
    assert btn.url == f"https://t.me/bot?start=file_{'a' * 24}_d3600"
    assert len(btn.url.split("?start=")[1]) <= 64


def _cb(chat_type):
    msg = SimpleNamespace(chat=SimpleNamespace(type=chat_type), reply_text=AsyncMock())
    return SimpleNamespace(id="1", _hub_answered=True, message=msg), msg


def test_alert_not_posted_in_group_but_posted_in_private():
    cb, msg = _cb("ChatType.SUPERGROUP")
    _run(answer_callback_safely(cb, "nope", show_alert=True))
    msg.reply_text.assert_not_awaited()
    cb, msg = _cb("ChatType.PRIVATE")
    _run(answer_callback_safely(cb, "nope", show_alert=True))
    msg.reply_text.assert_awaited_once()


def _link_client(info=None, error=None):
    new = SimpleNamespace(invite_link="https://t.me/+new")
    return SimpleNamespace(
        get_chat_invite_link=AsyncMock(return_value=info, side_effect=error),
        get_chat=AsyncMock(return_value=SimpleNamespace(username=None)),
        create_chat_invite_link=AsyncMock(return_value=new),
    )


def _entry():
    return {"id": -1001, "link": "https://t.me/+old", "source": "main_fsub"}


def test_dead_stored_link_is_replaced(monkeypatch):
    upd = AsyncMock()
    monkeypatch.setattr(req_fsub.db, "update_fsub_channel_link", upd, raising=False)
    info = SimpleNamespace(is_revoked=True, expire_date=None, member_limit=None, member_count=0)
    assert _run(req_fsub._get_link(_link_client(info), _entry())) == "https://t.me/+new"


def test_full_link_replaced_and_live_link_kept(monkeypatch):
    monkeypatch.setattr(req_fsub.db, "update_fsub_channel_link", AsyncMock(), raising=False)
    full = SimpleNamespace(is_revoked=False, expire_date=None, member_limit=5, member_count=5)
    assert _run(req_fsub._get_link(_link_client(full), _entry())) == "https://t.me/+new"
    ok = SimpleNamespace(
        is_revoked=False, expire_date=datetime.now() + timedelta(days=1), member_limit=5, member_count=1
    )
    assert _run(req_fsub._get_link(_link_client(ok), _entry())) == "https://t.me/+old"


def test_check_failure_keeps_stored_link():
    assert _run(req_fsub._get_link(_link_client(error=RuntimeError("net")), _entry())) == "https://t.me/+old"


def test_inline_flood_wait_below_outer_timeout():
    import verification

    assert verification._MAX_INLINE_FLOOD_WAIT < req_fsub._VERIFICATION_IO_TIMEOUT
