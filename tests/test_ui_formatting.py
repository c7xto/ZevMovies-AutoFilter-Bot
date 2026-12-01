import asyncio
from types import SimpleNamespace

# Kurigram's synchronous compatibility layer expects an event loop to exist
# while plugin modules register their handlers on newer Python versions.
asyncio.set_event_loop(asyncio.new_event_loop())

from plugins.filter import (  # noqa: E402
    _build_caption,
    _build_result_buttons,
    _build_results_caption,
    _display_title,
    _file_button_label,
    _flat_file_label,
    RESULT_BUTTON_MAX_WIDTH,
    _sort_results,
    clean_query,
    extract_attributes,
)
from plugins.search_indicator import _select_search_sticker  # noqa: E402
from plugins.start import CREDIT_CHANNEL_LABEL, _build_start_ui  # noqa: E402
from plugins import ui_text as u  # noqa: E402
from plugins.group_connect import _build_group_buttons  # noqa: E402
from plugins.mobile_ui import display_width  # noqa: E402


def test_search_indicator_selects_native_animated_magnifying_sticker():
    stickers = [
        SimpleNamespace(emoji="🔎", is_animated=False, file_id="static"),
        SimpleNamespace(emoji="🔍", is_animated=True, file_id="animated"),
    ]
    assert _select_search_sticker(stickers).file_id == "animated"


def test_home_screen_uses_live_count_and_clean_button_order():
    text, markup = _build_start_ui(
        {}, "Tester", 1_130_509, "ExampleMovieBot", "https://t.me/releases",
        "https://t.me/requests", first_name="Tester",
    )

    assert "📚 " + u.sans("1,130,509") + " " + u.sans("files ready") in text
    assert "Aavesham" not in text
    assert [[button.text for button in row] for row in markup.inline_keyboard] == [
        [u.BTN_SEARCH_GUIDE, "🌐 മലയാളം"],
        [u.BTN_NEW_RELEASES, u.BTN_REQUEST_GROUP],
        [CREDIT_CHANNEL_LABEL, u.BTN_CONTACT],
        [u.BTN_ADD_TO_GROUP],
    ]


def test_contact_takes_a_username_or_a_link():
    assert u.contact_url("@somebody") == u.contact_url("somebody") == "https://t.me/somebody"
    assert u.contact_url("https://example.com/me") == "https://example.com/me"


def test_display_title_removes_release_name_noise():
    filename = "Aavesham_2024_Malayalam_1080p_AMZN_WEB-DL_DDP5.1_HEVC-Telly.mkv"
    assert _display_title(filename) == ("Aavesham", "2024")
    assert extract_attributes(filename) == ("Malayalam", "1080p")


def test_display_title_cleans_series_and_promotional_handle():
    filename = "Reacher_S02E03_1080p_WEB-DL_English_x265_@channel.mkv"
    assert _display_title(filename) == ("Reacher S02E03", "")


def test_delivered_series_caption_keeps_the_selected_episode():
    file_doc = {
        "file_name": "Estonia.2023.S01E05.720p.WEBRip.H264.mkv",
        "file_size": 307 * 1024 * 1024,
    }
    caption = _build_caption({}, file_doc, 10, "examplemoviebot")
    assert caption == u.file_caption("Estonia.2023.S01E05.720p.WEBRip.H264.mkv")
    assert "S01E05" in caption and "720p" in caption


def test_spaced_acronym_and_duplicate_release_title_are_collapsed():
    filename = "K G F Chapter 1 2018 KGF Tamil 720p x265 mkv"
    assert _display_title(filename) == ("KGF Chapter 1", "2018")


def test_search_query_normalizes_filename_separators():
    assert clean_query("Aavesham_2024-Malayalam") == "aavesham 2024 malayalam"


def test_series_label_keeps_only_series_identity_and_structured_metadata():
    file_doc = {
        "_id": "a",
        "file_name": "Reacher_S01E03_Spoonful_2022_1080p-H265_DDP5.1_@spam.mkv",
        "file_size": 2 * 1024 * 1024 * 1024,
    }
    label = _flat_file_label(file_doc)
    assert label == "[2.00 GB] [S01E03] Reacher (2022)"
    assert "Spoonful" not in label
    assert not any(char in label for char in "_-@")
    assert "mkv" not in label.lower()


def test_movie_label_uses_clean_title_year_and_fixed_metadata_order():
    file_doc = {
        "file_name": "Aavesham_2024_Malayalam_1080p_WEB-DL_x265.mkv",
        "file_size": 500 * 1024 * 1024,
    }
    assert _flat_file_label(file_doc) == "[500.00 MB] Aavesham (2024) • Malayalam"


def test_long_series_title_is_trimmed_without_hiding_quality_fields():
    file_doc = {
        "file_name": (
            "A Very Long Series Name That Must Be Shortened S02E04 "
            "An Even Longer Episode Name English 1080p x265.mkv"
        ),
        "file_size": 700 * 1024 * 1024,
    }
    label = _flat_file_label(file_doc)
    assert len(label) > 40
    assert label.startswith("[700.00 MB] [S02E04] A Very Long Series Name That Must Be Shortened")
    assert "An Even Longer Episode Name" not in label
    assert label.endswith("• English")


def test_release_platform_is_not_mistaken_for_movie_title():
    file_doc = {
        "file_name": "Balan.The.Boy.2026.1080p.ZEE5.WEB-DL.Hindi.DDP5.1.x264.mkv",
        "file_size": 2650 * 1024 * 1024,
    }
    label = _flat_file_label(file_doc)
    assert label == "[2.59 GB] Balan The Boy (2026) • Hindi"


def test_real_release_group_suffix_cannot_leak_into_movie_title():
    file_doc = {
        "file_name": (
            "Balan The Boy 2026 1080p ZEE5 WEB DL MULTi "
            "DDP5 1 H 264 PMi XDMovies mkv"
        ),
        "file_size": 2_842_513_107,
    }
    label = _flat_file_label(file_doc)
    assert label == "[2.65 GB] Balan The Boy (2026) • Multi Audio"
    assert "ZEE5" not in label
    assert "XDMovies" not in label


def test_numeric_movie_title_is_not_mistaken_for_release_year():
    assert _display_title("1917 1080p WEB DL x264 mkv") == ("1917", "")


def test_flat_results_show_ten_files_without_grouping():
    results = [
        {
            "_id": str(index),
            "file_name": f"KGF Chapter 2 2022 Tamil {index} 1080p mkv",
            "file_size": index * 1024 * 1024,
        }
        for index in range(1, 12)
    ]
    rows, page, total_pages = _build_result_buttons(results, "session", 0)
    assert page == 0
    assert total_pages == 2
    assert len(rows) == 11
    assert all("KGF Chapter" in row[0].text for row in rows[:10])
    assert [b.text for b in rows[-1]] == ["1 / 2", u.NEXT]
    assert [b.callback_data for b in rows[-1]] == ["ignore", "page#session#1#2"]
    assert rows[0][0].callback_data == "sendfile#1#session"


def test_result_button_label_is_size_dot_cleaned_name():
    results = [
        {
            "_id": "movie",
            "file_name": "KGF_Chapter.1.2018-Kannada.720p.x265.mkv",
            "file_size": int(1.08 * 1024**3) + 1,
        },
        {"_id": "small", "file_name": "Clip.mp4", "file_size": 512},
        {"_id": "kb", "file_name": "Sub.srt", "file_size": 2048},
        {"_id": "mb", "file_name": "Movie 480p", "file_size": int(700.5 * 1024**2)},
    ]
    rows, _, _ = _build_result_buttons(results, "session", 0)
    # Only dots/underscores are cleaned; the hyphen and every release word stay.
    assert rows[0][0].text == "[1.08 GB] KGF Chapter 1 2018-Kannada 720p x265"
    assert rows[1][0].text == "[512.00 B] Clip"
    assert rows[2][0].text == "[2.00 KB] Sub srt"
    assert rows[3][0].text == "[700.50 MB] Movie 480p"
    assert all(len(row) == 1 for row in rows)


def test_long_raw_name_is_truncated_to_button_width():
    label = _file_button_label(
        {"file_name": "A " * 60 + "End.mkv", "file_size": 355 * 1024**2}
    )
    assert label.startswith("[355.00 MB] A A")
    assert label.endswith("…")
    assert display_width(label) <= RESULT_BUTTON_MAX_WIDTH


def test_middle_page_shows_back_and_next():
    results = [{"_id": str(i), "file_name": f"F {i}", "file_size": i} for i in range(25)]
    rows, page, total_pages = _build_result_buttons(results, "s", 1)
    assert (page, total_pages) == (1, 3)
    assert [b.text for b in rows[-1]] == [u.BACK, "2 / 3", u.NEXT]
    assert [b.callback_data for b in rows[-1]] == ["page#s#0#3", "ignore", "page#s#2#3"]
    rows, page, _ = _build_result_buttons(results, "s", 2)
    assert [b.text for b in rows[-1]] == [u.BACK, "3 / 3"]
    assert len(rows) == 6


def test_group_file_buttons_keep_auto_delete_without_external_link_arrows():
    rows = _build_group_buttons(
        [{"_id": "0123456789abcdef01234567", "file_name": "Movie 2026.mkv", "file_size": 1}],
        "examplemoviebot",
        "session",
        0,
        1,
        1,
        delete_seconds=900,
    )
    assert rows[0][0].callback_data is None
    assert rows[0][0].url == "https://t.me/examplemoviebot?start=file_0123456789abcdef01234567_d900"
    assert rows[0][0].text == "[1.00 B] Movie 2026"


def test_results_caption_contains_shared_count_and_page_header():
    caption = _build_results_caption("reacher 2022", 152, 0, 16, "7")
    assert caption == u.results_caption("reacher 2022", "7", 152, 1, 16)
    assert "152 - " in caption
    assert "1/16" in caption
    # Sessions page through at most 300 stored files; the true total stays.
    big = _build_results_caption("reacher 2022", 1520, 0, 30, "7")
    assert f"1,520 ({u.bold('showing')} 300) - " in big and "1/30" in big
    assert not any(character in caption for character in ("\u2800", "\u3164", "\u2060"))


def test_movie_results_sort_from_largest_to_smallest():
    results = [
        {"_id": "large", "file_name": "Movie 1080p", "file_size": 999},
        {"_id": "small", "file_name": "Movie 480p", "file_size": 1},
        {"_id": "medium", "file_name": "Movie 720p", "file_size": 500},
    ]
    assert [item["_id"] for item in _sort_results(results)] == ["large", "medium", "small"]


def test_series_results_sort_by_season_then_episode():
    results = [
        {"_id": "movie-small", "file_name": "Reacher Movie 2012", "file_size": 1},
        {"_id": "movie-large", "file_name": "Reacher Movie 2012 4K", "file_size": 999},
        {"_id": "s2e1", "file_name": "Reacher S02E01 1080p", "file_size": 300},
        {"_id": "s1e8", "file_name": "Reacher Season 1 Episode 8", "file_size": 200},
        {"_id": "s1e2-large", "file_name": "Reacher S01 EP02 1080p", "file_size": 400},
        {"_id": "s1e2-small", "file_name": "Reacher S01E02 720p", "file_size": 100},
        {"_id": "e3", "file_name": "Reacher E03 480p", "file_size": 50},
    ]
    assert [item["_id"] for item in _sort_results(results)] == [
        "s1e2-small", "s1e2-large", "e3", "s1e8", "s2e1",
        "movie-large", "movie-small"
    ]


def test_smart_result_deduplication_hides_duplicate_episode_titles():
    results = [
        {
            "_id": "first",
            "file_name": "Reacher S01E01 Welcome to Margrave 720p x265.mkv",
            "file_size": 300,
        },
        {
            "_id": "duplicate",
            "file_name": "Reacher S01E01 Pilot Episode 720p x265.mp4",
            "file_size": 300,
        },
        {
            "_id": "size-variant",
            "file_name": "Reacher S01E01 720p x265.mkv",
            "file_size": 400,
        },
    ]

    assert [item["_id"] for item in _sort_results(results)] == [
        "first", "size-variant"
    ]
