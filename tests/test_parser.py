from helpers.parser import parse_filename


def test_s01e_episode():
    x = parse_filename("Merry.Berry.Love.S01E10.1080p.mkv")
    assert (x["classification"], x["series_name"], x["season"], x["episode"], x["quality"], x["format"]) == ("series", "Merry Berry Love", 1, 10, "1080p", "mkv")


def test_episode_ranges_and_nxm():
    ranged = parse_filename("Show.S02E01-E05.mkv")
    assert (ranged["season"], ranged["episode"], ranged["episode_end"]) == (2, 1, 5)
    nxm = parse_filename("Other Show.1x05-07.720p.mp4")
    assert (nxm["classification"], nxm["series_name"], nxm["season"], nxm["episode"], nxm["episode_end"]) == ("series", "Other Show", 1, 5, 7)


def test_season_episode_words():
    x = parse_filename("The.Show.Season.2.Episode.3-5.WEB.mkv")
    assert (x["classification"], x["season"], x["episode"], x["episode_end"]) == ("series", 2, 3, 5)


def test_standalone_season_or_episode_is_pending():
    for filename in ("Show Season 2.mkv", "Show Episode 4.mkv", "Season 2.mkv", "Episode 4.mkv"):
        x = parse_filename(filename)
        assert x["classification"] == "pending"
        assert x["season"] is None and x["episode"] is None


def test_explicit_quality_language_and_format():
    x = parse_filename("A.Movie.1080p.English.mkv")
    assert (x["classification"], x["movie_title"], x["quality"], x["language"], x["format"]) == ("movie", "A Movie", "1080p", "english", "mkv")


def test_title_without_episode_is_not_assumed_series():
    x = parse_filename("Series Name S01E02.mkv")
    assert x["classification"] == "series" and x["series_name"] == "Series Name"


def test_all_required_episode_filename_notations():
    cases = (
        ("Drama.S01E01.1080p.mkv", 1, 1),
        ("Drama.S1E1.720p.mkv", 1, 1),
        ("Drama.S01.E01.WEB-DL.mkv", 1, 1),
        ("Drama.Season 1 Episode 1.480p.mp4", 1, 1),
        ("Drama.1x01.2160p.mkv", 1, 1),
        ("Drama.Season_01_Episode_01.4K.mkv", 1, 1),
    )
    for filename, season, episode in cases:
        result = parse_filename(filename)
        assert result["classification"] == "series", filename
        assert result["series_name"] == "Drama", filename
        assert (result["season"], result["episode"]) == (season, episode), filename


def test_year_and_quality_numbers_are_not_episode_metadata():
    for filename in ("Drama.2024.1080p.mkv", "Drama.4K.720p.mp4", "Drama.2024.WEB-DL.mkv"):
        result = parse_filename(filename)
        assert result["classification"] == "movie", filename
        assert result.get("season") is None and result.get("episode") is None


def test_extended_quality_labels_are_extracted():
    for label in ("360p", "4320p", "8k"):
        result = parse_filename(f"Drama.S01E01.{label}.mkv")
        assert result["quality"] == label


def test_channel_prefix_is_removed_from_searchable_title():
    result = parse_filename("@GM_MOVIEHUB_Ray_gunn_1080p.mkv")
    assert result["classification"] == "movie"
    assert result["movie_title"] == "Ray gunn"
    assert result["quality"] == "1080p"
    assert result["original_filename"] == "@GM_MOVIEHUB_Ray_gunn_1080p.mkv"


def test_ep_tags_are_parsed_with_or_without_season():
    standalone = parse_filename("Drama.EP02.1080p.mkv")
    assert standalone["classification"] == "series"
    assert standalone["series_name"] == "Drama"
    assert standalone["season"] is None
    assert standalone["episode"] == 2

    seasoned = parse_filename("Drama.S01EP02.1080p.mkv")
    assert (seasoned["series_name"], seasoned["season"], seasoned["episode"]) == ("Drama", 1, 2)



def test_additional_season_episode_filename_variants():
    cases = (
        ("Happy Anding S1 E2 1080p.mkv", "Happy Anding", 1, 2, "1080p"),
        ("Happy.Anding.Season.1.Ep.2.720p.mkv", "Happy Anding", 1, 2, "720p"),
        ("Happy Anding S01 EP02 2160p.mkv", "Happy Anding", 1, 2, "2160p"),
        ("Happy Anding 1 x 02 480p.mkv", "Happy Anding", 1, 2, "480p"),
        ("Happy Anding 2nd Season Episode 5 1080p.mkv", "Happy Anding", 2, 5, "1080p"),
    )
    for filename, title, season, episode, quality in cases:
        result = parse_filename(filename)
        assert result["classification"] == "series", filename
        assert result["series_name"] == title, filename
        assert (result["season"], result["episode"], result["quality"]) == (season, episode, quality), filename


def test_season_only_s_notation_remains_pending():
    result = parse_filename("Happy Anding S2 1080p.mkv")
    assert result["classification"] == "pending"
    assert result["season"] is None and result["episode"] is None
