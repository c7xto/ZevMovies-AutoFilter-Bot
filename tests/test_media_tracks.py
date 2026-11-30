"""Audio languages and picture size from a Matroska header. Offline."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

asyncio.set_event_loop(asyncio.new_event_loop())

from media_tracks import parse_tracks, read_tracks, with_tracks  # noqa: E402
from plugins import live_library as live  # noqa: E402
from plugins.release_identity import parse_release  # noqa: E402


def el(element, body):
    ident = element.to_bytes((element.bit_length() + 7) // 8, "big")
    return ident + (len(body) | 1 << 28).to_bytes(4, "big") + body


def audio(lang=None):
    return el(0xAE, el(0x83, b"\x02") + (el(0x22B59C, lang.encode()) if lang else b""))


def mkv(*entries, size=(1920, 1080), tail=b""):
    video = el(0xAE, el(0x83, b"\x01") + el(0xE0, el(0xB0, size[0].to_bytes(2, "big")) + el(0xBA, size[1].to_bytes(2, "big"))))
    tracks = el(0x1654AE6B, video + b"".join(entries))
    segment = b"\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff"  # unknown size, as live muxers write it
    return el(0x1A45DFA3, b"\x42\x86\x81\x01") + segment + el(0xEC, b"\0" * 50) + tracks + tail


def test_every_audio_track_and_the_picture_size_are_read():
    data = mkv(audio("tam"), audio("tel"), audio("hin"), audio(), tail=b"\x1f\x43\xb6\x75\x01")
    assert parse_tracks(data) == {"audio": ["Tamil", "Telugu", "Hindi", None], "quality": "1080p"}
    assert parse_tracks(mkv(audio("mal"), size=(1280, 534)))["quality"] == "720p"
    assert parse_tracks(mkv(audio("mal"), size=(3840, 1600)))["quality"] == "4K"


@pytest.mark.parametrize("data", [b"", b"PK\x03\x04zip", b"\x00\x00\x00\x18ftypmp42", mkv(audio("tam"))[:90], b"\x1aE\xdf\xa3\xff"])
def test_other_or_cut_files_give_nothing(data):
    assert parse_tracks(data) == {"audio": [], "quality": None}


def test_tracks_complete_the_name_but_one_track_never_overrules_it():
    plain = parse_release("City Mates S01E01.mkv")
    done = with_tracks(plain, {"audio": ["Tamil", "Telugu", "Tamil"], "quality": "720p"})
    assert done["languages"] == ["Tamil", "Telugu"] and done["qualities"] == ["720p"]
    named = parse_release("Life 2026 Malayalam 1080p.mkv")
    assert with_tracks(named, {"audio": ["English"], "quality": "720p"}) == named
    assert with_tracks(named, {"audio": ["Malayalam", "Hindi"], "quality": None})["languages"] == ["Malayalam", "Hindi"]
    dual = parse_release("Life 2026 Dual Audio.mkv")
    assert with_tracks(dual, {"audio": ["Hindi", "English"], "quality": None})["languages"] == ["Hindi", "English"]
    assert with_tracks(plain, {"audio": [None], "quality": None}) == plain


@pytest.mark.asyncio
async def test_a_download_problem_is_not_an_error():
    class Broken:
        async def stream_media(self, *_args, **_kwargs):
            raise RuntimeError("refused")
            yield b""

    assert await read_tracks(Broken(), "id") == {"audio": [], "quality": None}


@pytest.mark.asyncio
async def test_release_is_attached_with_the_files_real_languages(monkeypatch):
    monkeypatch.setattr(live, "release_metadata", AsyncMock(return_value={
        "id": 1, "kind": "tv", "title": "City Mates", "year": "2026", "poster": "p", "overview": "o"}))
    monkeypatch.setattr(live, "file_tracks", AsyncMock(return_value={"audio": ["Hindi", "Tamil"], "quality": "720p"}))
    persistence = SimpleNamespace(
        candidates=SimpleNamespace(find_one=AsyncMock(return_value=None)), finish=AsyncMock(), attach=AsyncMock())
    parsed = parse_release("City Mates S01E01.mkv")
    await live.resolve_candidate(
        {"identity": parsed["identity"], "parsed": parsed, "file": {}}, persistence, [-1], client=object())
    sent = persistence.attach.await_args.args[0]["parsed"]
    assert sent["languages"] == ["Hindi", "Tamil"] and sent["qualities"] == ["720p"]


def test_film_button_names_the_language_only_when_there_is_one():
    client = SimpleNamespace(me=SimpleNamespace(username="MyBot"))
    post = {"_id": "a" * 32, "season": None, "metadata": {"title": "Life", "year": "2026"}}

    def url(languages):
        return live.release_markup(client, post, {"languages": languages}).inline_keyboard[0][0].url

    assert url(["Hindi"]).endswith("life_2026_hindi")
    assert url(["Hindi", "Tamil"]).endswith("life_2026")
