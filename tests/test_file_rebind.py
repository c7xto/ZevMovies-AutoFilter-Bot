"""Bot switch safety: file_ids are bot-specific. Delivery never deletes rows on
a file-id error, stale rows are not tried, and a rebind run gives existing
rows the current bot's file_ids (all mocked: no Telegram, no MongoDB)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pymongo.errors import BulkWriteError
from pyrogram.errors import FileReferenceExpired, MediaEmpty
from pyrogram.file_id import FileId, FileType

from database.db import Database
from database.duplicate_spool import telegram_file_identity
from database.file_bot import current_file_bot, file_owner, is_stale_file, legacy_file_bot
from plugins import bulk_indexer
from plugins import filter as flt
from plugins.index_progress import IndexProgress

NEW_TOKEN = "222:new-secret"
OLD_TOKEN = "111:old-secret"


@pytest.fixture
def switched(monkeypatch):
    """Environment after the switch: BOT_TOKEN = new bot, OLD_BOT_TOKEN = old bot."""
    monkeypatch.setenv("BOT_TOKEN", NEW_TOKEN)
    monkeypatch.setenv("OLD_BOT_TOKEN", OLD_TOKEN)


def _doc_file_id(media_id, access_hash):
    return FileId(
        file_type=FileType.DOCUMENT, dc_id=2, media_id=media_id,
        access_hash=access_hash, file_reference=b"ref",
    ).encode()


# ── file_bot ownership ──────────────────────────────────────────────────────

def test_rows_without_file_bot_belong_to_the_old_bot_during_a_switch(switched):
    assert current_file_bot() == "222" and legacy_file_bot() == "111"
    assert file_owner({}) == "111"
    assert is_stale_file({"file_id": "x"})
    assert is_stale_file({"file_bot": "111"})
    assert not is_stale_file({"file_bot": "222"})


def test_without_old_token_legacy_rows_belong_to_the_current_bot(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", OLD_TOKEN)
    monkeypatch.delenv("OLD_BOT_TOKEN", raising=False)
    assert not is_stale_file({"file_id": "x"})
    assert is_stale_file({"file_bot": "999"})


# ── delivery ────────────────────────────────────────────────────────────────

def _client():
    sent = SimpleNamespace(id=9, chat=SimpleNamespace(id=1))
    return SimpleNamespace(
        me=SimpleNamespace(username="bot"),
        send_cached_media=AsyncMock(return_value=sent),
        copy_message=AsyncMock(return_value=sent),
        send_message=AsyncMock(),
    )


@pytest.fixture
def delivery(monkeypatch):
    monkeypatch.setattr(flt, "telegram_call", lambda fn, **_: fn())
    monkeypatch.setattr(flt, "_auto_delete_file", AsyncMock())
    marks = AsyncMock(return_value=True)
    deletes = AsyncMock()
    monkeypatch.setattr(flt.db, "mark_file_needs_rebind", marks, raising=False)
    monkeypatch.setattr(flt.db, "delete_file_by_id", deletes)
    return SimpleNamespace(marks=marks, deletes=deletes)


async def _send(client, file_data):
    return await flt._send_cached_file(
        client, chat_id=1, user_id=7, file_obj_id="abc", file_data=file_data, config={}, route="r", warn=False
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [FileReferenceExpired(), MediaEmpty()])
async def test_file_id_error_marks_needs_rebind_and_never_deletes(monkeypatch, delivery, error):
    monkeypatch.setenv("BOT_TOKEN", NEW_TOKEN)
    monkeypatch.delenv("OLD_BOT_TOKEN", raising=False)
    client = _client()
    client.send_cached_media.side_effect = error
    assert await _send(client, {"file_id": "fid", "file_name": "Leo 2023.mkv", "file_size": 1}) is False
    delivery.deletes.assert_not_awaited()
    delivery.marks.assert_awaited_once_with("fid")
    assert client.send_message.await_args.args[1] == flt.FILE_REFRESHING_TEXT


@pytest.mark.asyncio
async def test_stale_file_without_source_is_not_tried(switched, delivery):
    client = _client()
    assert await _send(client, {"file_id": "old", "file_name": "Leo 2023.mkv", "file_size": 1}) is False
    client.send_cached_media.assert_not_awaited()
    client.copy_message.assert_not_awaited()
    assert client.send_message.await_args.args[1] == flt.FILE_REFRESHING_TEXT
    delivery.marks.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_file_with_source_is_copied_from_the_channel(switched, delivery):
    client = _client()
    file_data = {"file_id": "old", "file_name": "Leo 2023.mkv", "file_size": 1,
                 "source_chat_id": -1005, "source_message_id": 42}
    assert await _send(client, file_data) is True
    client.send_cached_media.assert_not_awaited()
    kwargs = client.copy_message.await_args.kwargs
    assert (kwargs["chat_id"], kwargs["from_chat_id"], kwargs["message_id"]) == (1, -1005, 42)


@pytest.mark.asyncio
async def test_current_bot_file_is_sent_by_file_id(switched, delivery):
    client = _client()
    assert await _send(client, {"file_id": "new", "file_bot": "222", "file_name": "Leo.mkv", "file_size": 1})
    assert client.send_cached_media.await_args.kwargs["file_id"] == "new"


# ── search hides needs_rebind rows ──────────────────────────────────────────

class _Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    def max_time_ms(self, *a, **k):
        return self

    def __aiter__(self):
        async def gen():
            for doc in self.docs:
                yield doc
        return gen()


@pytest.mark.asyncio
async def test_search_hides_rows_marked_needs_rebind():
    from bson import ObjectId

    database = Database.__new__(Database)
    hidden = {"_id": ObjectId(), "file_id": "a", "file_name": "Leo 2023 720p", "file_size": 1, "needs_rebind": True}
    shown = {"_id": ObjectId(), "file_id": "b", "file_name": "Leo 2023 1080p", "file_size": 2}
    database.file_cols = [SimpleNamespace(find=lambda *a, **k: _Cursor([shown, hidden]))]
    database.readable_shard_indices = lambda: [0]
    database.mark_shard_reachable = lambda *a: None
    files, _ = await database._indexed_token_search([["leo"]], 10)
    assert [f["file_id"] for f in files] == ["b"]
    assert [f["file_id"] for f in await database.fetch_search_matches(["leo"])] == ["b"]


# ── rebind_files ────────────────────────────────────────────────────────────

class FakeCollection:
    def __init__(self, docs=(), fail=False):
        self.docs = [dict(d) for d in docs]
        self.fail = fail
        self.writes = 0

    @staticmethod
    def _match(doc, query):
        if "$or" in query:
            return any(FakeCollection._match(doc, clause) for clause in query["$or"])
        for key, value in query.items():
            if isinstance(value, dict) and "$in" in value:
                if doc.get(key) not in value["$in"]:
                    return False
            elif doc.get(key) != value:
                return False
        return True

    def find(self, query, projection=None):
        return _Cursor([d for d in self.docs if self._match(d, query)])

    async def bulk_write(self, operations, ordered=False):
        if self.fail:
            raise BulkWriteError({"writeErrors": [{"index": 0, "code": 1}]})
        self.writes += 1
        for operation in operations:
            for doc in self.docs:
                if self._match(doc, operation._filter):
                    doc.update(operation._doc.get("$set", {}))
                    for key in operation._doc.get("$unset", {}):
                        doc.pop(key, None)
                    break


def _rebind_db(registry, shards):
    database = Database.__new__(Database)
    database.registry_col = FakeCollection(registry)
    database.file_cols = shards
    return database


@pytest.mark.asyncio
async def test_rebind_matches_by_unique_id_and_telegram_identity_across_shards():
    old_doc, new_doc = _doc_file_id(77, 1), _doc_file_id(77, 2)  # same media, other bot
    assert telegram_file_identity(old_doc) == telegram_file_identity(new_doc)
    registry = [
        {"_id": "r1", "file_id": "old-a", "file_unique_id": "UA", "cluster": 1},
        {"_id": "r2", "file_id": old_doc, "telegram_identity": telegram_file_identity(old_doc)},  # location unknown
    ]
    shard1 = FakeCollection([{"_id": 1, "file_id": "old-a", "needs_rebind": True}])
    shard2 = FakeCollection([{"_id": 2, "file_id": old_doc}])
    database = _rebind_db(registry, [shard1, shard2])
    files = [
        {"file_id": "new-a", "file_unique_id": "UA", "source_chat_id": -100, "source_message_id": 5},
        {"file_id": new_doc, "file_unique_id": "", "source_chat_id": -100, "source_message_id": 6},
        {"file_id": "brand-new", "file_unique_id": "UZ", "source_chat_id": -100, "source_message_id": 7},
    ]
    rebound, current, unmatched = await database.rebind_files(files, "222")
    assert (rebound, current) == (2, 0)
    assert [f["file_id"] for f in unmatched] == ["brand-new"]
    assert shard1.docs[0] == {"_id": 1, "file_id": "new-a", "file_bot": "222",
                              "source_chat_id": -100, "source_message_id": 5}
    assert shard2.docs[0]["file_id"] == new_doc and shard2.docs[0]["file_bot"] == "222"
    assert {d["_id"]: d["file_id"] for d in database.registry_col.docs} == {"r1": "new-a", "r2": new_doc}

    # Re-running the same batch converges: nothing rebound twice.
    rebound, current, unmatched = await database.rebind_files(files[:2], "222")
    assert (rebound, current, unmatched) == (0, 2, [])


@pytest.mark.asyncio
async def test_rebind_keeps_registry_unchanged_when_a_shard_write_fails():
    registry = [{"_id": "r1", "file_id": "old-a", "file_unique_id": "UA", "cluster": 1}]
    database = _rebind_db(registry, [FakeCollection([{"_id": 1, "file_id": "old-a"}], fail=True)])
    with pytest.raises(BulkWriteError):
        await database.rebind_files([{"file_id": "new-a", "file_unique_id": "UA"}], "222")
    assert database.registry_col.docs[0]["file_id"] == "old-a"


@pytest.mark.asyncio
async def test_same_media_twice_in_a_batch_is_rebound_once():
    registry = [{"_id": "r1", "file_id": "old-a", "file_unique_id": "UA", "cluster": 1}]
    shard = FakeCollection([{"_id": 1, "file_id": "old-a"}])
    database = _rebind_db(registry, [shard])
    files = [{"file_id": "new-1", "file_unique_id": "UA"}, {"file_id": "new-2", "file_unique_id": "UA"}]
    assert (await database.rebind_files(files, "222"))[:2] == (1, 1)
    assert shard.docs[0]["file_id"] == database.registry_col.docs[0]["file_id"] == "new-1"


@pytest.mark.asyncio
async def test_new_rows_record_the_bot_that_saved_them(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", NEW_TOKEN)
    database = Database.__new__(Database)
    database.registry_col = None
    database.dbs = [object()]
    database.get_db_size = AsyncMock(return_value=0)
    inserted = []

    async def insert_many(docs, ordered=False):
        inserted.extend(docs)
        return SimpleNamespace(inserted_ids=list(range(len(docs))))

    database.file_cols = [SimpleNamespace(insert_many=insert_many)]
    database._invalidate_file_count = lambda: None
    database.increment_language_counters = AsyncMock()
    await database.save_files_bulk([{"file_id": "f1", "file_name": "Leo 2023.mkv"}])
    assert inserted[0]["file_bot"] == "222"


# ── rebind run through the bulk indexer ─────────────────────────────────────

def _message(mid, file_id, unique_id):
    document = SimpleNamespace(file_id=file_id, file_unique_id=unique_id, file_name=f"Movie {mid}.mkv",
                               file_size=10, mime_type="video/x-matroska")
    return SimpleNamespace(id=mid, empty=False, document=document, video=None, audio=None)


@pytest.mark.asyncio
async def test_rebind_run_updates_rows_saves_only_new_files_and_keeps_its_own_checkpoint(monkeypatch, switched):
    fake_db = SimpleNamespace(
        get_index_task_document=AsyncMock(return_value={"lock_token": "t", "state": "running"}),
        renew_index_task=AsyncMock(return_value=True),
        rebind_files=AsyncMock(side_effect=lambda files, bot: (1, 0, files[1:])),
        save_files_bulk=AsyncMock(return_value=(1, 0)),
        set_index_progress=AsyncMock(return_value=True),
        resolve_index_failure=AsyncMock(),
        release_index_task=AsyncMock(return_value=True),
        get_total_files=AsyncMock(return_value=5),
        count_file_bots=AsyncMock(return_value={"current": 1, "other": 4, "total": 5}),
    )
    monkeypatch.setattr(bulk_indexer, "db", fake_db)
    monkeypatch.setattr(bulk_indexer, "telegram_call", lambda fn, **_: fn())
    monkeypatch.setattr(bulk_indexer, "background_turn", AsyncMock())
    monkeypatch.setattr(bulk_indexer, "_spawn_index_log", lambda coroutine, *a: coroutine.close())
    client = SimpleNamespace(get_messages=AsyncMock(return_value=[_message(1, "n1", "U1"), _message(2, "n2", "U2")]))
    status = SimpleNamespace(edit_text=AsyncMock())

    await bulk_indexer.run_indexer(client, status, -1005, 2, 1, "t", mode=bulk_indexer.REBIND_MODE)

    assert fake_db.rebind_files.await_args.args[1] == "222"
    assert [f["file_id"] for f in fake_db.save_files_bulk.await_args.args[0]] == ["n2"]
    fake_db.set_index_progress.assert_awaited_with(-1005, 2, progress_key="rebind:222:-1005")
    fake_db.release_index_task.assert_awaited_with(-1005, "t", "complete")
    assert "Rebind" in status.edit_text.await_args.args[0]
    assert "Rebound  `1`" in status.edit_text.await_args.args[0]


def test_rebind_progress_render_and_keys(switched):
    progress = IndexProgress(1, 100, mode="rebind")
    progress.rebound = 7
    assert "Rebind • Running" in progress.render() and "Rebound  `7`" in progress.render()
    assert "Rebound" not in IndexProgress(1, 100).render()
    assert bulk_indexer.progress_key(-1005) == "-1005"
    # Bot-scoped: a rollback / later switch gets its own rebind checkpoint.
    assert bulk_indexer.progress_key(-1005, bulk_indexer.REBIND_MODE) == "rebind:222:-1005"
    assert bulk_indexer.progress_key(-1005, bulk_indexer.REBIND_MODE, "111") == "rebind:111:-1005"


def _callback(data, status):
    return SimpleNamespace(
        data=data,
        message=SimpleNamespace(chat=SimpleNamespace(id=9), edit_text=AsyncMock(return_value=status)),
        from_user=SimpleNamespace(id=9, first_name="Admin", mention="Admin"),
    )


def _handler_db(monkeypatch, task=None, progress=100):
    fake_db = SimpleNamespace(
        get_index_task=AsyncMock(return_value=(task or {}).get("state")),
        get_index_task_document=AsyncMock(return_value=task),
        get_index_progress=AsyncMock(return_value=progress),
        enqueue_index_task=AsyncMock(),
        clear_rebind_progress=AsyncMock(),
        clear_index_progress=AsyncMock(),
    )
    monkeypatch.setattr(bulk_indexer, "db", fake_db)
    monkeypatch.setattr(bulk_indexer, "answer_callback_safely", AsyncMock())
    monkeypatch.setattr(bulk_indexer, "_spawn_index_log", lambda coroutine, *a: coroutine.close())
    return fake_db


@pytest.mark.asyncio
async def test_rebind_button_queues_a_rebind_task(monkeypatch, switched):
    fake_db = _handler_db(monkeypatch)
    status = SimpleNamespace(id=55, edit_text=AsyncMock())
    await bulk_indexer.start_rebind(None, _callback("rebindidx#-1005#9000", status))
    fake_db.get_index_progress.assert_awaited_with("rebind:222:-1005")
    assert fake_db.enqueue_index_task.await_args.args == (-1005, 9000, 101, 9, 55, 9)
    assert fake_db.enqueue_index_task.await_args.kwargs == {"mode": "rebind"}


@pytest.mark.asyncio
async def test_finished_rebind_offers_a_rerun_from_message_one(monkeypatch, switched):
    fake_db = _handler_db(monkeypatch, progress=9000)
    callback = _callback("rebindidx#-1005#9000", SimpleNamespace(id=55, edit_text=AsyncMock()))
    await bulk_indexer.start_rebind(None, callback)
    fake_db.enqueue_index_task.assert_not_awaited()
    button = callback.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.callback_data == "rebindreset#-1005#9000"

    fake_db.get_index_progress.return_value = 0  # checkpoint cleared by the restart
    await bulk_indexer.restart_rebind(None, _callback(button.callback_data, SimpleNamespace(id=56, edit_text=AsyncMock())))
    fake_db.clear_rebind_progress.assert_awaited_once_with(-1005)
    assert fake_db.enqueue_index_task.await_args.args[2] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("handler,data", [
    ("start_bulk_index", "bulkindex#-1005#9000"),
    ("reset_and_index", "resetidx#-1005#9000"),
])
async def test_queued_rebind_is_not_overwritten_by_a_normal_index(monkeypatch, handler, data):
    fake_db = _handler_db(monkeypatch, task={"mode": "rebind", "state": "queued"})
    callback = _callback(data, SimpleNamespace(id=55, edit_text=AsyncMock()))
    await getattr(bulk_indexer, handler)(None, callback)
    fake_db.enqueue_index_task.assert_not_awaited()
    fake_db.clear_index_progress.assert_not_awaited()
    assert "Rebind is queued" in callback.message.edit_text.await_args.args[0]


@pytest.mark.asyncio
async def test_clear_index_progress_also_clears_that_chats_rebind_checkpoints():
    settings = {"_id": "index_progress", "-1005": 10, "rebind:111:-1005": 5, "rebind:222:-1005": 7,
                "rebind:222:-1006": 9}

    class Settings:
        async def find_one(self, query):
            return dict(settings)

        async def update_one(self, query, update):
            for key in update["$unset"]:
                settings.pop(key, None)

    database = Database.__new__(Database)
    database.main_db = {"settings": Settings()}
    await database.clear_index_progress(-1005)
    assert settings == {"_id": "index_progress", "rebind:222:-1006": 9}
    settings["rebind:222:-1005"] = 1
    await database.clear_rebind_progress(-1005)
    assert "rebind:222:-1005" not in settings and settings["rebind:222:-1006"] == 9


@pytest.mark.asyncio
async def test_registry_is_not_moved_when_no_movie_row_matched():
    registry = [{"_id": "r1", "file_id": "old-a", "file_unique_id": "UA", "cluster": 1}]
    database = _rebind_db(registry, [FakeCollection([{"_id": 1, "file_id": "something-else"}])])
    rebound, current, unmatched = await database.rebind_files([{"file_id": "new-a", "file_unique_id": "UA"}], "222")
    assert (rebound, current, unmatched) == (0, 0, [])
    assert database.registry_col.docs[0]["file_id"] == "old-a"
