"""Bounded in-memory fuzzy ranking helper; query only MongoDB's normalized lookup paths."""
import re
from difflib import SequenceMatcher

from database.files import find_title_candidates


def normalize(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _score(query, text, title=False):
    if not query or not text:
        return 0.0
    if query == text:
        return 1.0 if title else 0.97
    if text.startswith(query):
        return 0.91 if title else 0.84
    if query in text:
        return 0.86 if title else 0.78
    q_tokens, text_tokens = query.split(), set(text.split())
    if len(q_tokens) > 1:
        coverage = sum(token in text_tokens for token in q_tokens) / len(q_tokens)
    else:
        coverage = 0.0
    fuzzy = SequenceMatcher(None, query, text).ratio()
    return max(fuzzy, coverage * 0.82)


def rank(query, records, limit=10):
    q = normalize(query)
    if not q or not isinstance(records, dict):
        return []
    scored = []
    for key, item in records.items():
        if not isinstance(item, dict):
            continue
        title_fields = (item.get("search_title"), item.get("title"), item.get("movie_title"), item.get("series_name"))
        filename = item.get("normalized_filename") or item.get("original_filename")
        other_fields = (filename, item.get("search_text"), item.get("caption"))
        title_texts = [normalize(value) for value in title_fields if value]
        other_texts = [normalize(value) for value in other_fields if value]
        score = max((_score(q, text, title=True) for text in title_texts), default=0.0)
        score = max(score, max((_score(q, text) for text in other_texts), default=0.0))
        if score >= 0.48:
            scored.append((score, key, item))
    return [
        {"id": key, **item, "score": round(score, 3)}
        for score, key, item in sorted(
            scored,
            key=lambda row: (-row[0], normalize(row[2].get("title") or row[2].get("series_name") or row[2].get("movie_title") or "")),
        )[:limit]
    ]


async def search(query, limit=10, candidate_limit=50):
    """Search the bounded MongoDB title lookup, then fuzzy-rank its candidates."""
    records = await find_title_candidates(query, limit=candidate_limit)
    return rank(query, records, limit=limit)
