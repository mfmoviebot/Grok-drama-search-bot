"""Helpers for admin-managed words or phrases hidden from file labels and captions."""
import re

from database.mongodb import MongoStore

store = MongoStore()


async def get_text_filters(persistence=None):
    data = await (persistence or store).get("settings/text_filters")
    if isinstance(data, dict):
        values = data.values()
    elif isinstance(data, (list, tuple)):
        values = data
    else:
        values = ()
    return [str(value).strip() for value in values if isinstance(value, str) and str(value).strip()]


def remove_filtered_text(text, filters):
    """Remove configured phrases case-insensitively and normalize leftover spacing."""
    result = str(text or "")
    for phrase in sorted({str(item).strip() for item in filters if str(item).strip()}, key=len, reverse=True):
        result = re.sub(re.escape(phrase), "", result, flags=re.IGNORECASE)
    result = re.sub(r"[ \t]{2,}", " ", result)
    result = re.sub(r"\s+([,.;:!?])", r"\1", result)
    result = re.sub(r"[,;|·\-–—]+\s*([,;|·\-–—])", r"\1", result)
    return result.strip(" \t\r\n,;|·-–—")
