"""Conservative filename parser for movie/series indexing."""
import re

QUALITY = re.compile(r"(?i)\b(4320p|2160p|8k|4k|1080p|720p|540p|480p|360p)\b")
EPISODE_PATTERNS = (
    # S01E02, S1 E2, S01 EP02, S1 Episode 2
    re.compile(r"(?i)\bS[ ._-]*(\d{1,3})[ ._-]*(?:E|EP|EPISODE)[ ._-]*(\d{1,4})(?:\s*[-–]\s*(?:E|EP)?[ ._-]*(\d{1,4}))?\b"),
    # 1x02, 1 X 02
    re.compile(r"(?i)\b(\d{1,2})\s*[xX]\s*(\d{1,3})(?:\s*[-–]\s*(\d{1,3}))?\b"),
    # Season 1 Episode 2, Season 1 Ep 2, Season 1 E2
    re.compile(r"(?i)\bSeason[ ._-]*(\d{1,2})[ ._-]*(?:Episode|Ep|E)[ ._-]*(\d{1,3})(?:\s*[-–]\s*(\d{1,3}))?\b"),
    # 1st Season Episode 2 / 2nd Season Ep 3
    re.compile(r"(?i)\b(\d{1,2})(?:st|nd|rd|th)[ ._-]*Season[ ._-]*(?:Episode|Ep|E)[ ._-]*(\d{1,3})(?:\s*[-–]\s*(\d{1,3}))?\b"),
)
SEASON_ONLY = re.compile(r"(?i)\b(?:Season[ ._-]*\d{1,2}|S[ ._-]*\d{1,3}|\d{1,2}(?:st|nd|rd|th)[ ._-]*Season)\b")
EPISODE_ONLY = re.compile(r"(?i)\b(?:Episode|Ep|EP)[ ._-]*\d{1,3}\b")
EP_TAG = re.compile(r"(?i)\bEP[ ._-]*(\d{1,4})(?:\s*[-–]\s*EP?[ ._-]*(\d{1,4}))?\b")
FORMAT_EXTS = {"mkv", "mp4", "avi", "mov", "wmv", "webm", "m4v", "mpg", "mpeg", "ts", "m2ts", "flv", "mp3", "m4a", "aac", "flac", "wav", "ogg"}
LANGUAGES = ("english", "hindi", "tamil", "telugu", "malayalam", "kannada", "bengali", "spanish", "french", "german", "japanese", "korean", "chinese", "arabic", "russian")
LANGUAGE_TAG = re.compile(r"(?i)(?:^|[ ._\[\](){}-])(?:" + "|".join(LANGUAGES) + r")(?:$|[ ._\[\](){}-])")


def _title(value):
    return re.sub(r"[._-]+", " ", value).strip(" ._-[](){}").strip()


def parse_filename(filename):
    """Extract only explicit metadata; unresolved season/episode forms stay pending."""
    name = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
    stem, dot, suffix = name.rpartition(".")
    ext = suffix.lower() if dot and suffix.lower() in FORMAT_EXTS else None
    if not ext:
        stem = name
    # Strip common channel/uploader labels (e.g. @GM_MOVIEHUB_) before
    # deriving the title. Preserve the original filename in the record.
    stem = re.sub(r"(?i)^@gm_moviehub[_ .-]+", "", stem)
    stem = re.sub(r"^@[A-Z0-9]+(?:_[A-Z0-9]+)*_", "", stem)
    stem = re.sub(r"[._]+", " ", stem)
    q = QUALITY.search(stem)
    language = LANGUAGE_TAG.search(stem)
    out = {
        "original_filename": filename,
        "format": ext,
        "quality": q.group(1).lower() if q else None,
        "language": language.group(0).strip(" ._[](){}-").lower() if language else None,
        "classification": "pending",
        "series_name": None,
        "season": None,
        "episode": None,
        "episode_end": None,
    }
    for pattern in EPISODE_PATTERNS:
        match = pattern.search(stem)
        if match:
            season, episode, end = match.groups()
            title = _title(stem[:match.start()])
            if title:
                out.update(classification="series", series_name=title, season=int(season), episode=int(episode), episode_end=int(end or episode))
            return out
    episode_match = EP_TAG.search(stem)
    if episode_match:
        title = _title(stem[:episode_match.start()])
        if title:
            out.update(classification="series", series_name=title, episode=int(episode_match.group(1)),
                       episode_end=int(episode_match.group(2) or episode_match.group(1)))
        return out
    # A season or episode without the other component cannot be safely assigned to a series.
    if SEASON_ONLY.search(stem) or EPISODE_ONLY.search(stem):
        return out

    clean = QUALITY.sub(" ", stem)
    clean = LANGUAGE_TAG.sub(" ", clean)
    clean = re.sub(r"(?i)\b(?:multi|dual)[ ._-]*(?:audio|audio)\b", " ", clean)
    title = _title(clean)
    if title:
        out.update(classification="movie", movie_title=title)
    return out
