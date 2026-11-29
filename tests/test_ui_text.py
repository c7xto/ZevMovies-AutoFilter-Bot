import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from plugins import ui_text as u  # noqa: E402


def test_bold_letters_digits_and_passthrough():
    assert u.bold("Movie Hub") == "𝗠𝗼𝘃𝗶𝗲 𝗛𝘂𝗯"
    assert u.bold("A1z9") == "𝗔𝟭𝘇𝟵"
    assert u.bold("🎬 -: é") == "🎬 -: é"


def test_italic_and_small_caps():
    assert u.italic("Hi 5") == "𝘏𝘪 5"
    assert u.small_caps("Movie!") == "ᴍᴏᴠɪᴇ!"


def test_fonts_leave_html_tags_and_entities_alone():
    assert u.bold("<b>Hi</b> &amp; go") == "<b>𝗛𝗶</b> &amp; 𝗴𝗼"
    assert u.small_caps('<a href="x">y</a>') == '<a href="x">ʏ</a>'


def test_all_texts_non_empty():
    for text in (
        u.start_text("Alex"), u.results_caption("q", "Alex", 1, 1, 1), u.no_results_text("q"),
        u.file_caption("a.mkv"), u.delete_warning(3), u.file_deleted_text(),
        u.request_expired_text(), u.force_join_text(), u.poster_caption("Leo", 2023, "Tamil"),
        u.BACK, u.NEXT, u.DOWNLOAD_NOW, u.BRAND,
    ):
        assert text.strip()
    assert "GET FILE" in u.BTN_GET_FILE or "𝗚𝗘𝗧" in u.BTN_GET_FILE


def test_results_caption_numbers_and_escaping():
    text = u.results_caption("a<b>", "J&J", 1234, 2, 9)
    assert "1,234" in text and "2/9" in text
    assert "a&lt;b&gt;" in text and "J&amp;J" in text
    assert "<b>" not in text.split("<code>")[1].split("</code>")[0]


def test_no_results_escapes_query_and_has_examples():
    text = u.no_results_text("<script>")
    assert "&lt;script&gt;" in text and "<script>" not in text
    assert "Lost S01E01" in text and "SpiderMan No Way Home" in text


def test_start_text_escapes_name_and_file_caption_audio():
    assert "&lt;x&gt;" in u.start_text("<x>")
    assert "Hindi" in u.file_caption("a.mkv", "Hindi")
    assert "5" in u.delete_warning(5)


def test_start_media_is_uploaded_once_then_reused(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from plugins import start
    monkeypatch.setattr(start, "_start_media_file_ids", {})
    ref = start._start_media_ref(start.DEFAULT_START_MEDIA)
    assert ref.endswith("movie_hub_start.mp4") and ref != start.DEFAULT_START_MEDIA  # local upload path
    start._remember_start_media(start.DEFAULT_START_MEDIA, SimpleNamespace(animation=SimpleNamespace(file_id="FID")))
    assert start._start_media_ref(start.DEFAULT_START_MEDIA) == "FID"
    assert start._start_media_ref("https://x/y.mp4") == "https://x/y.mp4"
