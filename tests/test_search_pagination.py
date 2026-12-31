import asyncio

from plugins import search
from helpers.text_filters import remove_filtered_text


class FilterStore:
    async def get(self, path):
        assert path == "settings/text_filters"
        return {"hide": "PRIVATE WORD"}


def _records(count=23):
    return [
        {"file_unique_id": f"uid{i}", "file_size": 132_090_000, "series_name": "Merry Berry Love PRIVATE WORD",
         "season": 1 + i // 20, "episode": i + 1, "quality": "1080p", "caption": "Watch PRIVATE WORD now"}
        for i in range(count)
    ]


def test_file_result_label_puts_size_first_and_hides_configured_phrase():
    label = search.file_result_label(_records(1)[0], ["PRIVATE WORD"])
    assert label.startswith("[125.97MB]")
    assert "Merry Berry Love" in label
    assert "PRIVATE WORD" not in label.upper()
    assert label.endswith("S01E01")


def test_file_result_label_prefers_original_filename_and_keeps_filename_details():
    record = {
        "file_size": 132_090_000,
        "original_filename": "Merry.Berry.Love.S01E01.1080p.mkv",
        "series_name": "Merry Berry Love",
        "season": 1,
        "episode": 1,
    }
    label = search.file_result_label(record)
    assert label == "[125.97MB] Merry.Berry.Love.S01E01.1080p.mkv"
    assert search.file_result_label(record, ["Merry.Berry"]) == "[125.97MB] Love.S01E01.1080p.mkv"


def test_result_page_displays_only_ten_file_buttons_and_next_back(monkeypatch):
    monkeypatch.setattr(search, "store", FilterStore())
    state = {"records": _records(), "quality": None, "season": None, "episode": None, "page": 0}
    text, keyboard = asyncio.run(search.result_page(state, "a1b2c3d4", 0))
    assert text == "Files 1–10 of 23."
    assert len(keyboard.inline_keyboard[2:-1]) == 10
    assert keyboard.inline_keyboard[0][0].text == "Send All"
    assert keyboard.inline_keyboard[0][0].callback_data == "sendall:a1b2c3d4"
    assert [button.text for button in keyboard.inline_keyboard[1]] == ["Select Quality", "Select Season", "Select Episode"]
    assert [button.callback_data for button in keyboard.inline_keyboard[1]] == [
        "filtermenu:quality:a1b2c3d4", "filtermenu:season:a1b2c3d4", "filtermenu:episode:a1b2c3d4"
    ]
    assert [button.text for button in keyboard.inline_keyboard[-1]] == ["‹ Back", "Next ›"]
    assert "PRIVATE WORD" not in str(keyboard).upper()


def test_result_filter_menu_values_and_filtered_page(monkeypatch):
    monkeypatch.setattr(search, "store", FilterStore())
    state = {"records": _records(), "quality": None, "season": None, "episode": None, "page": 0}
    assert search.result_filter_options(state, "quality") == [None, "1080p"]
    state["season"] = 2
    assert search.result_filter_options(state, "episode")[1:] == [21, 22, 23]
    text, keyboard = asyncio.run(search.result_page(state, "a1b2c3d4", 0))
    assert text == "Files 1–3 of 3. Filters: season 2."
    assert len(keyboard.inline_keyboard[2:-1]) == 3


def test_filter_text_removal_is_case_insensitive_and_normalizes_spaces():
    assert remove_filtered_text("Merry PRIVATE WORD Berry", ["private word"]) == "Merry Berry"


def test_filter_menu_paginates_all_options_without_exceeding_telegram_keyboard_limits():
    state = {"episode_options": [None, *range(1, 101)], "page": 0}
    first, page = search.filter_menu_keyboard(state, "episode", "a1b2c3d4", 0)
    second, second_page = search.filter_menu_keyboard(state, "episode", "a1b2c3d4", 1)
    assert page == 0 and second_page == 1
    assert first.inline_keyboard[0][0].text == "All"
    assert second.inline_keyboard[0][0].text == "70"
    assert second.inline_keyboard[30][0].text == "100"
    assert first.inline_keyboard[-2][0].text == "‹ Previous"
    assert sum(len(row) for row in first.inline_keyboard) <= 100


def test_result_page_sorts_files_by_numeric_season_and_episode():
    records = [
        {"file_unique_id": "e2", "original_filename": "the_story_untold_S01E02_1080p.mkv", "season": 1, "episode": 2, "quality": "1080p"},
        {"file_unique_id": "s2e1", "original_filename": "the_story_untold_S02E01_1080p.mkv", "season": 2, "episode": 1, "quality": "1080p"},
        {"file_unique_id": "e1", "original_filename": "the_story_untold_S01E01_1080p.mkv", "season": 1, "episode": 1, "quality": "1080p"},
    ]
    state = {"records": records, "quality": None, "season": None, "episode": None, "page": 0}
    pairs = search._filtered_pairs(state)
    assert [record["file_unique_id"] for _, record in pairs] == ["e1", "e2", "s2e1"]
