"""People whose search found nothing are told once when the title arrives."""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pyrogram.errors import FloodWait, PeerIdInvalid, UserIsBlocked

from database.db import Database
from database.mixins.requests import MAX_MISSED_SEARCHERS
from plugins import live_library, realtime_indexer


class _Missed:
    """The few collection calls the missed-search code uses."""

    def __init__(self, docs=()):
        self.docs = {doc["_id"]: doc for doc in docs}
        self.updates = []

    async def find_one(self, query):
        return self.docs.get(query["_id"])

    async def update_one(self, query, update, upsert=False):
        self.updates.append(update)
        doc = self.docs.setdefault(query["_id"], {"_id": query["_id"]})
        doc.update(update.get("$set", {}))
        if "$push" in update:
            push = update["$push"]["searchers"]
            doc["searchers"] = (doc.get("searchers", []) + push["$each"])[push["$slice"]:]
        if "$pull" in update:
            gone = update["$pull"]["searchers"]["id"]
            doc["searchers"] = [s for s in doc.get("searchers", []) if s["id"] != gone]

    def find(self, query):
        word = re.compile(query["_id"]["$regex"])
        assert query["searchers.0"] == {"$exists": True}
        docs = [d for d in self.docs.values() if word.search(d["_id"]) and d.get("searchers")]

        class Cursor:
            async def __aiter__(self):
                for doc in docs:
                    yield doc

        return Cursor()


def _database(docs=()):
    database = Database.__new__(Database)
    database.main_db = {"missed_searches": _Missed(docs)}
    return database


def _doc(query, *user_ids):
    key = re.sub(r"[^a-z0-9 ]", "", query.lower())
    return {"_id": key, "original": query, "searchers": [{"id": u, "at": 1.0} for u in user_ids]}


async def test_a_missed_search_remembers_who_searched_once_and_only_the_newest():
    database = _database()
    col = database.main_db["missed_searches"]
    await database.log_missed_search("Leo 2023", 7)
    await database.log_missed_search("Leo 2023", 7)
    await database.log_missed_search("Leo 2023")
    assert [s["id"] for s in col.docs["leo 2023"]["searchers"]] == [7]
    assert set(col.docs["leo 2023"]["searchers"][0]) == {"id", "at"}
    assert sum("$push" in update for update in col.updates) == 1
    for user_id in range(100, 100 + MAX_MISSED_SEARCHERS + 5):
        await database.log_missed_search("Leo 2023", user_id)
    kept = [s["id"] for s in col.docs["leo 2023"]["searchers"]]
    assert len(kept) == MAX_MISSED_SEARCHERS and kept[-1] == 100 + MAX_MISSED_SEARCHERS + 4 and 7 not in kept


async def test_only_people_who_searched_for_that_title_are_found():
    database = _database([
        _doc("Leo 2023", 1, 2, 2), _doc("leo", 3), _doc("Leo 1998", 4), _doc("Leo Das", 5),
        _doc("Premam", 6), _doc("leo movie"),
    ])
    found = await database.missed_searchers_for("Leo 2023 Malayalam 1080p HDRip mkv")
    assert [(m["key"], m["query"], m["user_ids"]) for m in found] == [
        ("leo 2023", "Leo 2023", [1, 2]), ("leo", "leo", [3]),
    ]
    assert await database.missed_searchers_for("Leo 2023 1080p mkv", limit=1) == [
        {"key": "leo 2023", "query": "Leo 2023", "user_ids": [1]}
    ]
    await database.forget_missed_searcher("leo 2023", 1)
    assert (await database.missed_searchers_for("Leo 2023 1080p mkv"))[0]["user_ids"] == [2]


def _wire(monkeypatch, database, *, requesters=(), send=None):
    """Run the fulfilment job against a fake library and a fake Telegram."""

    async def iter_matching_requests(_file_name):
        for user_id in requesters:
            yield {"user_id": user_id, "movie_name": "leo"}

    files = [
        {"file_name": "Leo 2023 Tamil 1080p WEB-DL mkv", "file_size": 3 * 1024**3},
        {"file_name": "Leo 2023 Tamil 480p HDRip mkv", "file_size": 500 * 1024**2},
        {"file_name": "Leo 2023 Tamil 480p HDRip mkv", "file_size": 500 * 1024**2},
        {"file_name": "Leo Das 2019 720p mkv", "file_size": 900 * 1024**2},
    ]
    fake = SimpleNamespace(
        iter_matching_requests=iter_matching_requests,
        missed_searchers_for=database.missed_searchers_for,
        forget_missed_searcher=database.forget_missed_searcher,
        get_search_page=AsyncMock(return_value={"results": files}),
        delete_pending_request=AsyncMock(),
        delete_user=AsyncMock(),
    )
    monkeypatch.setattr(realtime_indexer, "db", fake)
    client = SimpleNamespace(me=SimpleNamespace(username="LibraryBot"), send_message=send or AsyncMock())
    return fake, client


async def test_searchers_get_one_card_and_requesters_are_not_told_twice(monkeypatch):
    database = _database([_doc("Leo 2023", 1, 2, 3)])
    fake, client = _wire(monkeypatch, database, requesters=[1])
    await realtime_indexer._fulfill_matching_requests(client, "Leo 2023 Tamil 1080p WEB-DL mkv")

    sent = [call.kwargs for call in client.send_message.await_args_list]
    assert [message["chat_id"] for message in sent] == [1, 2, 3]
    assert "requested" in sent[0]["text"]  # user 1 asked for it: the request notice only
    card = sent[1]
    assert card["text"] == sent[2]["text"]
    assert "<b>Leo 2023</b> is now available" in card["text"]
    assert "• 480p · 500.00 MB\n• 1080p · 3.00 GB\n" in card["text"]
    assert card["text"].count("480p") == 1 and "720p" not in card["text"]
    assert card["reply_markup"].inline_keyboard[0][0].url == "https://t.me/LibraryBot?start=search_leo_2023"
    fake.get_search_page.assert_awaited_once()
    assert database.main_db["missed_searches"].docs["leo 2023"]["searchers"] == []

    # More files of the same title arrive: nobody is told again.
    await realtime_indexer._fulfill_matching_requests(client, "Leo 2023 Tamil 480p HDRip mkv")
    assert client.send_message.await_count == 4  # only the pending request repeats in this fake
    assert all(call.kwargs["chat_id"] == 1 for call in client.send_message.await_args_list[3:])


async def test_two_matching_searches_of_one_person_are_one_card(monkeypatch):
    database = _database([_doc("Leo 2023", 2), _doc("leo", 2, 3)])
    _fake, client = _wire(monkeypatch, database)
    await realtime_indexer._fulfill_matching_requests(client, "Leo 2023 Tamil 1080p WEB-DL mkv")
    assert [call.kwargs["chat_id"] for call in client.send_message.await_args_list] == [2, 3]
    assert all(doc["searchers"] == [] for doc in database.main_db["missed_searches"].docs.values())


async def test_people_who_cannot_be_reached_are_forgotten_without_a_retry(monkeypatch):
    async def send(chat_id, **_kwargs):
        if chat_id == 1:
            raise UserIsBlocked()
        if chat_id == 2:
            raise PeerIdInvalid()

    database = _database([_doc("Leo 2023", 1, 2, 3)])
    send = AsyncMock(side_effect=send)
    fake, client = _wire(monkeypatch, database, send=send)
    await realtime_indexer._fulfill_matching_requests(client, "Leo 2023 Tamil 1080p WEB-DL mkv")
    assert send.await_count == 3
    fake.delete_user.assert_awaited_once_with(1)
    assert database.main_db["missed_searches"].docs["leo 2023"]["searchers"] == []


async def test_a_flood_wait_keeps_the_people_not_yet_told(monkeypatch):
    async def send(chat_id, **_kwargs):
        if chat_id == 2:
            raise FloodWait(value=10_000)

    database = _database([_doc("Leo 2023", 1, 2, 3)])
    _fake, client = _wire(monkeypatch, database, send=AsyncMock(side_effect=send))
    with pytest.raises(FloodWait):
        await realtime_indexer._fulfill_matching_requests(client, "Leo 2023 Tamil 1080p WEB-DL mkv")
    left = database.main_db["missed_searches"].docs["leo 2023"]["searchers"]
    assert [s["id"] for s in left] == [2, 3]


async def test_the_card_still_goes_when_the_library_cannot_be_listed(monkeypatch):
    database = _database([_doc("Leo 2023", 2)])
    fake, client = _wire(monkeypatch, database)
    fake.get_search_page = AsyncMock(side_effect=RuntimeError("busy"))
    await realtime_indexer._fulfill_matching_requests(client, "Leo 2023 Tamil 1080p WEB-DL mkv")
    text = client.send_message.await_args.kwargs["text"]
    assert "is now available" in text and "•" not in text


async def test_the_notice_waits_for_the_rest_of_the_batch(monkeypatch):
    media = {"file_id": "abc", "file_unique_id": "unique", "file_name": "Leo 2023 1080p.mkv"}
    enqueue = AsyncMock(return_value="job")
    monkeypatch.setattr(live_library.db, "save_file", AsyncMock(return_value=(True, "Saved")), raising=False)
    monkeypatch.setattr(live_library.db, "enqueue_request_fulfillment", enqueue, raising=False)
    monkeypatch.setattr(
        live_library, "find_indexed_file", AsyncMock(return_value=({"_id": "1", **media, "file_size": 1}, 0))
    )
    persistence = SimpleNamespace(
        enqueue_candidate=AsyncMock(),
        finish=AsyncMock(return_value=SimpleNamespace(matched_count=0)),
        receipts=MagicMock(),
    )
    await live_library.ingest_receipt({"_id": "r", "media": media, "announce": True}, persistence)
    enqueue.assert_awaited_once_with("Leo 2023 1080p.mkv", live_library.REQUEST_NOTICE_DELAY_SECONDS)
    assert live_library.REQUEST_NOTICE_DELAY_SECONDS >= 60
