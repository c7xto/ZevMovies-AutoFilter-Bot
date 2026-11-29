"""Admin panel fixes: named channel in Check access, Refresh with no change, short missed-search keys."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pyrogram.errors import ChannelInvalid, MessageNotModified

from plugins import file_manager, releases_admin


def _callback(data):
    message = SimpleNamespace(edit_text=AsyncMock())
    return SimpleNamespace(data=data, message=message, id="1", from_user=SimpleNamespace(id=1))


@pytest.mark.asyncio
async def test_check_access_names_the_channel_that_failed():
    callback = _callback("live_check")
    config = {"db_channels": [-1001111111111, -1002222222222], "update_channel_id": -1003333333333}

    async def validate(client, source):
        if source == -1002222222222:
            raise ChannelInvalid()

    with patch.object(releases_admin, "answer_callback_safely", AsyncMock()), \
            patch.object(releases_admin.db, "get_config", AsyncMock(return_value=config)), \
            patch.object(releases_admin, "validate_source", validate), \
            patch.object(releases_admin, "store") as store:
        store.return_value.watch = AsyncMock()
        await releases_admin.live_controls(SimpleNamespace(), callback)
    text = callback.message.edit_text.await_args.args[0]
    assert "-1002222222222" in text and "ChannelInvalid" in text


@pytest.mark.asyncio
async def test_refresh_with_identical_content_is_quiet():
    callback = _callback("live_status")
    callback.message.edit_text = AsyncMock(side_effect=MessageNotModified())
    status = {"indexed": 0, "pending": 0, "retrying": 0, "queued": 0, "review": 0, "uncertain": 0, "sources": []}
    with patch.object(releases_admin.db, "get_config", AsyncMock(return_value={})), \
            patch.object(releases_admin, "store") as store:
        store.return_value.status = AsyncMock(return_value=status)
        await releases_admin.show_live_status(SimpleNamespace(), callback)  # must not raise


def test_missed_search_keys_fit_callback_data():
    long_query = "ഒരു വളരെ നീണ്ട മലയാളം സിനിമ പേര് " * 4
    data = f"fm_clear_missed#{file_manager._missed_key(long_query)}"
    assert len(data.encode("utf-8")) <= 64
    assert file_manager._missed_key(long_query) == file_manager._missed_key(long_query)
