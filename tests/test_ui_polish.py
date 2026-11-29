from plugins import filter as flt


def test_delivery_markup_links_and_empty_omitted(monkeypatch):
    monkeypatch.setenv("MAIN_CHANNEL_LINK", "https://t.me/main")
    m = flt._delivery_markup({"update_channel": "https://t.me/new", "main_group": ""})
    urls = [b.url for row in m.inline_keyboard for b in row]
    assert urls == ["https://t.me/main", "https://t.me/new"]
    m = flt._delivery_markup({"main_channel_link": "", "update_channel": "", "main_group": ""})
    assert m is None


def test_delivery_markup_without_main_channel_link_has_no_channel_button(monkeypatch):
    monkeypatch.delenv("MAIN_CHANNEL_LINK", raising=False)
    assert flt._delivery_markup({"update_channel": "", "main_group": ""}) is None


def _label(name):
    return flt._file_button_label({"file_name": name, "file_size": 1}, max_width=200)


def test_label_removes_uploader_tags():
    assert _label("KGF 2 (2022) @ExampleChannel Malayalam 720p HDRip") == "[1.00 B] KGF 2 (2022) Malayalam 720p HDRip"
    assert _label("KGF Chapter 2 2022 @TG UPDATES1 Tamil HQ HDRip 1080p") == "[1.00 B] KGF Chapter 2 2022 Tamil HQ HDRip 1080p"
    assert "TG" not in _label("KGF.2.2022.@TG_UPDATES.Tamil.HDRip")


def test_clean_name_sites_brackets_and_separators():
    c = flt._clean_file_name
    assert c("www.TamilBlasters.com - Leo (2023) Tamil 1080p") == "Leo (2023) Tamil 1080p"
    assert c("[TamilBlasters] Leo 2023 | @SampleMovies | Tamil") == "Leo 2023 | Tamil"
    assert c("Leo [Dual Audio] [1080p] x265 Tamil") == "Leo [Dual Audio] [1080p] x265 Tamil"


def test_caption_name_cleaned_and_ext_tail_dropped():
    cap = flt._build_caption({}, {"file_name": "Leo 2023 @ExampleChannel Tamil 1080p mkv", "file_size": 1}, 3, "bot")
    assert "@ExampleChannel" not in cap and "1080p" in cap and not cap.split("</code>")[0].endswith("mkv")


def test_small_subtitle_archives_count_as_subtitles():
    from plugins import filter as flt
    assert flt._is_subtitle({"file_name": "Breaking Bad S01 Subtitles zip", "file_size": 116 * 1024})
    assert flt._is_subtitle({"file_name": "Breaking Bad S01 sub en zip", "file_size": 224 * 1024})
    assert not flt._is_subtitle({"file_name": "Breaking Bad S01E01 720p ESubs", "file_size": 350 * 1024 * 1024})
    assert not flt._is_subtitle({"file_name": "Movie Pack zip", "file_size": 900 * 1024 * 1024})
