import asyncio
from types import SimpleNamespace

from plugins import live_library, ui_text
from plugins.ui_text import poster_search_url, poster_slug


def test_slug_basic_and_decodes_to_query():
    slug = poster_slug("Spider-Man: No Way Home", 2021, "Hindi, English")
    assert slug == "spider_man_no_way_home_2021_hindi_english"
    assert slug.replace("_", " ") == "spider man no way home 2021 hindi english"


def test_slug_unicode_and_symbols():
    assert poster_slug("Amélie!", None, None) == "amelie"
    assert poster_slug("  ***  ", 2020) == "2020"
    assert poster_slug("神 Movie", 2020, "Tamil") == "movie_2020_tamil"


def test_slug_long_title_capped_at_word_boundary():
    slug = poster_slug("The " + "Extraordinarily " * 10 + "Long Title", 2024, "Hindi")
    assert len(slug) <= 57
    assert set(slug) <= set("abcdefghijklmnopqrstuvwxyz0123456789_")
    assert not slug.endswith("_") and not slug.startswith("_")
    assert len("search_" + slug) <= 64
    assert poster_slug("x" * 100) == "x" * 57


def test_start_payload_never_exceeds_telegram_64_chars():
    for title in ("x" * 200, "ab " * 80, "Word " * 30, "A" * 56 + " B"):
        url = ui_text.poster_button_url("MyBot", "a" * 32, title, 2024, "Hindi, English")
        payload = url.split("?start=", 1)[1]
        assert payload.startswith("search_") and len(payload) <= 64
    release = ui_text.poster_button_url("MyBot", "a" * 32, "Dune", season=1)
    assert len(release.split("?start=", 1)[1]) <= 64


def test_title_without_latin_letters_falls_back_to_release_link():
    assert ui_text.poster_button_url("MyBot", "b" * 32, "神", 2020) == (
        "https://t.me/MyBot?start=release_" + "b" * 32
    )


def test_caption_and_button_url():
    assert ui_text.bold("Dune") in ui_text.poster_caption("Dune", 2021, "English")
    assert poster_search_url("MyBot", "Dune", 2021, "English") == (
        "https://t.me/MyBot?start=search_dune_2021_english"
    )


def _post(poster=True, season=None):
    meta = {"title": "Dune", "year": 2021}
    if poster:
        meta["poster"] = "http://x/p.jpg"
    return {"_id": "a" * 32, "metadata": meta, "season": season}


def test_release_caption_and_markup():
    summary = {"languages": ["Hindi", "English"]}
    client = SimpleNamespace(me=SimpleNamespace(username="MyBot"))
    post = _post(season=2)
    assert ui_text.bold("Dune · Season 2") in live_library.release_caption(post, summary)
    markup = live_library.release_markup(client, post, summary)
    button = markup.inline_keyboard[0][0]
    assert button.text == ui_text.DOWNLOAD_NOW
    # Series: SxxEyy files lack "season 2", so link the exact release list.
    assert button.url == "https://t.me/MyBot?start=release_" + "a" * 32
    assert len(markup.inline_keyboard) == 1 and len(markup.inline_keyboard[0]) == 1


def test_movie_poster_links_title_search():
    summary = {"languages": ["English"]}
    client = SimpleNamespace(me=SimpleNamespace(username="MyBot"))
    markup = live_library.release_markup(client, _post(season=None), summary)
    assert markup.inline_keyboard[0][0].url == "https://t.me/MyBot?start=search_dune_2021_english"
