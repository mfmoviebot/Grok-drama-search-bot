"""Fuzzy series search and dynamic season/episode/quality delivery workflows."""
import asyncio
import hashlib
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote_plus
import aiohttp
from pyrogram import filters
from pyrogram.errors import FloodWait
from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from database.mongodb import MongoStore
from database.files import find_title_candidates
from database.users import touch_user, get_user
from database.premium import get_subscription, is_premium
from helpers.search import rank, normalize
from helpers.cache import search_cache
from helpers.text_filters import get_text_filters, remove_filtered_text
from helpers.auto_delete import parse_delete_after, schedule_message
from helpers.peers import call_with_peer_warmup

store = MongoStore()
log = logging.getLogger(__name__)
cache = search_cache
_CACHE_INFLIGHT = {}
SELECTIONS = {}
PENDING_DELIVERIES = {}
BULK = set()
PAGE_SIZE = 10
FILTER_PAGE_SIZE = 70
DEFAULT_AUTO_DELETE_SECONDS = 60
_BOT_USERNAME_CACHE = None
_IMDB_CACHE = {}
_IMDB_CACHE_TTL = 6 * 60 * 60


_TMDB_CACHE_TTL = 30 * 24 * 60 * 60
_TMDB_MEMORY_CACHE = {}


async def _fetch_tmdb_details(title):
    """Find a TV drama on TMDb and persist metadata in MongoDB for 30 days."""
    api_key = os.getenv("TMDB_API_KEY", "").strip()
    title = str(title or "").strip()
    if not api_key or not title:
        return None
    normalized = normalize(title)
    cache_id = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    now = time.time()
    cached = _TMDB_MEMORY_CACHE.get(cache_id)
    if cached and now - cached[0] < _TMDB_CACHE_TTL:
        return cached[1]
    # MongoDB cache survives Render restarts and is shared across bot workers.
    try:
        saved = await store.get(f"tmdb_metadata/{cache_id}")
        if isinstance(saved, dict) and now - float(saved.get("cached_at", 0)) < _TMDB_CACHE_TTL:
            details = saved.get("details")
            _TMDB_MEMORY_CACHE[cache_id] = (now, details)
            return details
    except Exception as exc:
        log.debug("TMDb cache read skipped (%s)", type(exc).__name__)
    try:
        timeout = aiohttp.ClientTimeout(total=5.0, connect=2.5)
        headers = {"Accept": "application/json"}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(
                "https://api.themoviedb.org/3/search/tv",
                params={"api_key": api_key, "query": title, "include_adult": "false"},
            ) as response:
                if response.status != 200:
                    log.warning("TMDb search returned HTTP %s", response.status)
                    return None
                data = await response.json(content_type=None)
            results = data.get("results", []) if isinstance(data, dict) else []
            if not results:
                return None
            # TMDb search is already relevance-ranked; select its first TV match.
            match = results[0]
            tv_id = match.get("id")
            if not tv_id:
                return None
            async with session.get(
                f"https://api.themoviedb.org/3/tv/{int(tv_id)}",
                params={"api_key": api_key},
            ) as response:
                if response.status != 200:
                    log.warning("TMDb details returned HTTP %s", response.status)
                    return None
                data = await response.json(content_type=None)
        if not isinstance(data, dict) or not data.get("id"):
            return None
        poster_path = data.get("poster_path") or match.get("poster_path") or ""
        genres = data.get("genres") or []
        details = {
            "title": str(data.get("name") or match.get("name") or title),
            "year": str((data.get("first_air_date") or match.get("first_air_date") or "")[:4] or "N/A"),
            "genre": ", ".join(str(g.get("name")) for g in genres if isinstance(g, dict) and g.get("name")) or "N/A",
            "plot": str(data.get("overview") or match.get("overview") or "No summary available."),
            "rating": str(data.get("vote_average") or match.get("vote_average") or "N/A"),
            "runtime": (f"{data.get('number_of_seasons')} seasons" if data.get("number_of_seasons") else "TV Drama"),
            "poster": ("https://image.tmdb.org/t/p/w500" + poster_path) if poster_path else "",
            "tmdb_id": str(data.get("id")),
            "imdb_id": str(data.get("imdb_id") or ""),
        }
        _TMDB_MEMORY_CACHE[cache_id] = (now, details)
        try:
            await store.set(f"tmdb_metadata/{cache_id}", {"cached_at": now, "details": details})
        except Exception as exc:
            log.debug("TMDb cache write skipped (%s)", type(exc).__name__)
        return details
    except Exception as exc:
        log.warning("TMDb lookup failed (%s)", type(exc).__name__)
        return None


async def _send_tmdb_card(client, chat_id, title):
    """Send TMDb poster and compact drama details; file search remains independent."""
    details = await _fetch_tmdb_details(title)
    if not details:
        # Preserve the existing optional IMDb card as a fallback.
        return await _send_imdb_card(client, chat_id, title)
    plot = details["plot"]
    if len(plot) > 360:
        plot = plot[:357].rstrip() + "..."
    caption = (
        f"🎭 <b>{details['title']}</b> ({details['year']})\n"
        f"⭐ TMDb: <b>{details['rating']}/10</b>  •  {details['runtime']}\n"
        f"🏷️ {details['genre']}\n\n📝 {plot}"
    )
    buttons = [[InlineKeyboardButton("🎬 View on TMDb", url=f"https://www.themoviedb.org/tv/{details['tmdb_id']}")]]
    if details.get("imdb_id"):
        buttons.append([InlineKeyboardButton("⭐ View on IMDb", url=f"https://www.imdb.com/title/{details['imdb_id']}/")])
    keyboard = InlineKeyboardMarkup(buttons)
    poster = details.get("poster", "")
    try:
        if poster.startswith("https://"):
            return await client.send_photo(chat_id, poster, caption=caption, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        return await client.send_message(chat_id, caption, reply_markup=keyboard, parse_mode=ParseMode.HTML)
    except Exception as exc:
        log.debug("TMDb card send skipped (%s)", type(exc).__name__)
        return None


async def _fetch_imdb_details(title):
    """Fetch optional title metadata from OMDb using Render's IMDB_API env var."""
    api_key = os.getenv("IMDB_API", "").strip()
    title = str(title or "").strip()
    if not api_key or not title:
        return None
    cache_key = normalize(title)
    cached = _IMDB_CACHE.get(cache_key)
    now = time.time()
    if cached and now - cached[0] < _IMDB_CACHE_TTL:
        return cached[1]
    try:
        timeout = aiohttp.ClientTimeout(total=4.0, connect=2.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                "https://www.omdbapi.com/",
                params={"apikey": api_key, "t": title},
            ) as response:
                if response.status != 200:
                    return None
                data = await response.json(content_type=None)
        if not isinstance(data, dict) or data.get("Response") != "True":
            return None
        details = {
            "title": str(data.get("Title") or title),
            "year": str(data.get("Year") or "N/A"),
            "genre": str(data.get("Genre") or "N/A"),
            "plot": str(data.get("Plot") or "No summary available."),
            "rating": str(data.get("imdbRating") or "N/A"),
            "runtime": str(data.get("Runtime") or "N/A"),
            "poster": str(data.get("Poster") or ""),
            "imdb_id": str(data.get("imdbID") or ""),
        }
        _IMDB_CACHE[cache_key] = (now, details)
        return details
    except Exception as exc:
        log.debug("IMDb metadata lookup skipped (%s)", type(exc).__name__)
        return None


async def _send_imdb_card(client, chat_id, title):
    """Send a compact poster/details card before the normal file-result controls."""
    details = await _fetch_imdb_details(title)
    if not details:
        return None
    plot = details["plot"]
    if len(plot) > 360:
        plot = plot[:357].rstrip() + "..."
    caption = (
        f"🎭 <b>{details['title']}</b> ({details['year']})\n"
        f"⭐ IMDb: <b>{details['rating']}/10</b>  •  {details['runtime']}\n"
        f"🏷️ {details['genre']}\n\n"
        f"📝 {plot}"
    )
    keyboard = None
    if details["imdb_id"]:
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("⭐ View on IMDb", url=f"https://www.imdb.com/title/{details['imdb_id']}/")
        ]])
    poster = details["poster"]
    if poster and poster.casefold().startswith("https://") and poster.casefold() != "n/a":
        try:
            return await client.send_photo(
                chat_id, poster, caption=caption, reply_markup=keyboard, parse_mode=ParseMode.HTML
            )
        except Exception as exc:
            log.debug("IMDb poster send skipped (%s)", type(exc).__name__)
    try:
        return await client.send_message(
            chat_id, caption, reply_markup=keyboard, parse_mode=ParseMode.HTML
        )
    except Exception as exc:
        # IMDb is optional: metadata delivery must never block the file search.
        log.debug("IMDb details card send skipped (%s)", type(exc).__name__)
        return None

def _timestamp(): return datetime.now(timezone.utc).isoformat()
def not_found_text(query):
    """Explain why a title may be missing and preserve the attempted query."""
    return (
        f'Your search “{query}” was not found in the database.\n\n'
        "Please check the spelling, or try the title without special characters "
        "such as : ; _ ' \" * ! ? , . /"
    )


def google_search_keyboard(query):
    """Offer an external Google search for a title missing from our database."""
    url = "https://www.google.com/search?q=" + quote_plus(str(query), safe="")
    return InlineKeyboardMarkup([[InlineKeyboardButton("Search on Google", url=url)]])


async def _cached_candidates(query, metrics=None):
    """Get indexed candidates, coalescing concurrent misses for the same title."""
    key = normalize(query)
    candidates = cache.get(key)
    if candidates is not None:
        if metrics is not None:
            metrics["cache_hit"] = True
            metrics["coalesced"] = False
            metrics["database_ms"] = 0.0
        return candidates

    task = _CACHE_INFLIGHT.get(key)
    coalesced = task is not None
    if task is None:
        cache_generation = cache.generation
        async def load():
            started = time.perf_counter()
            try:
                result = await find_title_candidates(query, limit=100)
                if cache.generation == cache_generation:
                    cache.set(key, result)
                return result, (time.perf_counter() - started) * 1000
            finally:
                _CACHE_INFLIGHT.pop(key, None)
        task = asyncio.create_task(load())
        _CACHE_INFLIGHT[key] = task
    candidates, database_ms = await asyncio.shield(task)
    if metrics is not None:
        metrics["cache_hit"] = False
        metrics["coalesced"] = coalesced
        metrics["database_ms"] = database_ms
    return candidates



def invalidate_search_cache():
    """Invalidate title candidates after a file is added or changed."""
    cache.invalidate()


def _search_metrics(query, message):
    chat_type = str(getattr(getattr(message, "chat", None), "type", "unknown")).lower().rsplit(".", 1)[-1]
    return {
        "request_timestamp": datetime.now(timezone.utc).isoformat(),
        "started": time.perf_counter(),
        "query": str(query)[:120],
        "chat_type": chat_type,
        "cache_hit": False,
        "coalesced": False,
        "database_ms": 0.0,
        "processing_ms": 0.0,
        "telegram_ms": 0.0,
    }


def _log_search(metrics, outcome):
    total_ms = (time.perf_counter() - metrics["started"]) * 1000
    log.info(
        "search_performance requested_at=%s chat_type=%s query=%r cache_hit=%s coalesced=%s database_ms=%.1f processing_ms=%.1f telegram_ms=%.1f total_ms=%.1f outcome=%s",
        metrics["request_timestamp"], metrics["chat_type"], metrics["query"], metrics["cache_hit"], metrics["coalesced"],
        metrics["database_ms"], metrics["processing_ms"], metrics["telegram_ms"], total_ms, outcome,
    )


def _background(coro, label):
    task = asyncio.create_task(coro)
    def done(completed):
        try:
            completed.result()
        except Exception as exc:
            log.warning("Background %s failed (%s)", label, type(exc).__name__)
    task.add_done_callback(done)
    return task

def _duration_label(seconds):
    for unit, label in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds % unit == 0:
            amount = seconds // unit
            return f"{amount} {label}{'' if amount == 1 else 's'}"
    return f"{seconds} seconds"
def _prune_states():
    now=time.time()
    for key,val in list(SELECTIONS.items()):
        if now-val.get('created',now)>1800: SELECTIONS.pop(key,None)
def _key(item): return str(item.get('file_unique_id') or item.get('id') or '')


def is_private_chat(message):
    chat_type = str(getattr(getattr(message, "chat", None), "type", "")).lower().split(".")[-1]
    return chat_type in {"private", "user"}


async def _bot_username(client):
    global _BOT_USERNAME_CACHE
    if _BOT_USERNAME_CACHE:
        return _BOT_USERNAME_CACHE
    configured = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
    if re.fullmatch(r"[A-Za-z0-9_]{5,32}", configured):
        _BOT_USERNAME_CACHE = configured
        return configured
    try:
        me = await asyncio.wait_for(client.get_me(), timeout=1.25)
        username = str(getattr(me, "username", "") or "").strip().lstrip("@")
        if re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
            _BOT_USERNAME_CACHE = username
            return username
    except Exception as exc:
        log.warning("Pyrogram could not resolve bot username (%s); trying Bot API fallback", type(exc).__name__)

    # Pyrogram's MTProto get_me can fail transiently even while the bot is
    # handling updates. The Bot API uses the same token and can still resolve
    # the username needed to construct Telegram deep links.
    token = getattr(client, "bot_token", None)
    if token:
        try:
            timeout = aiohttp.ClientTimeout(total=1.5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(f"https://api.telegram.org/bot{token}/getMe") as response:
                    data = await response.json(content_type=None)
            username = str(((data or {}).get("result") or {}).get("username") or "").strip().lstrip("@")
            if (data or {}).get("ok") and re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
                _BOT_USERNAME_CACHE = username
                return username
            log.warning("Bot API getMe did not return a usable bot username")
        except Exception as exc:
            # Do not log exception text: HTTP errors may include the secret bot token in their URL.
            log.warning("Bot API username fallback failed (%s)", type(exc).__name__)
    return None


def pm_open_keyboard(bot_username, payload):
    """Button that opens the bot PM with a deep-link payload."""
    if not bot_username:
        return None
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📂 Open in PM", url=f"https://t.me/{bot_username}?start={payload}")
    ]])


def _series_files(rows):
    groups={}
    for item in rows:
        if not isinstance(item,dict): continue
        name=item.get('series_name')
        if not name: continue
        groups.setdefault(str(name).strip(),[]).append(item)
    return groups

def available_seasons(records):
    return sorted({int(x['season']) for x in records if str(x.get('season','')).isdigit()})
def available_episodes(records,season):
    return sorted({int(x['episode']) for x in records if str(x.get('season','')).isdigit() and int(x['season'])==int(season) and str(x.get('episode','')).isdigit()})
def available_qualities(records,season,episode):
    values={str(x.get('quality')).strip() for x in records if x.get('quality') and str(x.get('season','')).isdigit() and int(x['season'])==int(season) and str(x.get('episode','')).isdigit() and int(x['episode'])==int(episode)}
    return sorted(values,key=lambda q:(int(''.join(c for c in q if c.isdigit()) or 0),q.casefold()))
def select_records(records,season=None,episode=None,quality=None):
    out=[]
    for x in records:
        if season is not None and str(x.get('season'))!=str(season): continue
        if episode is not None and str(x.get('episode'))!=str(episode): continue
        if quality is not None and str(x.get('quality') or 'Unknown').casefold()!=str(quality).casefold(): continue
        out.append(x)
    return out

def _selection(uid, records, title, query):
    _prune_states(); token=uuid.uuid4().hex[:8]
    SELECTIONS[(int(uid),token)]={'records':records,'series':title,'query':query,'quality':None,'season':None,'episode':None,'page':0,'created':time.time()}
    return token


def _filtered_pairs(state):
    result = []
    for index, record in enumerate(state.get("records", [])):
        if state.get("quality") and str(record.get("quality") or "").casefold() != str(state["quality"]).casefold():
            continue
        if state.get("season") is not None and str(record.get("season")) != str(state["season"]):
            continue
        if state.get("episode") is not None and str(record.get("episode")) != str(state["episode"]):
            continue
        result.append((index, record))
    return result


def file_result_label(record, text_filters=()):
    size = record.get("file_size")
    try:
        size_label = f"{float(size) / (1024 * 1024):.2f}MB"
    except (TypeError, ValueError):
        size_label = "size ?"
    original_filename = record.get("original_filename")
    title = original_filename or record.get("movie_title") or record.get("series_name") or "Media"
    if original_filename:
        title = str(title).rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    title = remove_filtered_text(title, text_filters)
    if original_filename and text_filters:
        title = re.sub(r"[._]{2,}", ".", title).strip("._")
    episode = record.get("episode")
    season = record.get("season")
    if not original_filename and season is not None and episode is not None:
        title = f"{title} S{int(season):02d}E{int(episode):02d}"
    label = f"[{size_label}] {title}".strip()
    return label[:64] if label else f"[{size_label}] Media"


def delivery_filename(record):
    """Return a stable human title for result labels and delivered captions."""
    title = record.get("movie_title") or record.get("series_name")
    if not title:
        title = record.get("original_filename") or "Media"
        title = str(title).rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        if "." in title:
            title = title.rsplit(".", 1)[0]
    season, episode = record.get("season"), record.get("episode")
    if season is not None and episode is not None:
        try:
            title = f"{title} S{int(season):02d}E{int(episode):02d}"
        except (TypeError, ValueError):
            pass
    return str(title).strip()


def search_start_payload(query):
    """Build a readable Telegram start payload within its 64-character limit."""
    text = str(query or "Search").strip()
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_-") or "Search"
    if len("search_" + slug) <= 64:
        return "search_" + slug
    suffix = hashlib.blake2s(text.encode("utf-8"), digest_size=3).hexdigest()
    return "search_" + slug[:50].rstrip("_-") + "_" + suffix


def result_filter_options(state, kind):
    base_state = {**state, kind: None}
    if kind == "season":
        base_state["episode"] = None
    records = [record for _, record in _filtered_pairs(base_state)]
    if kind == "quality":
        values = sorted({str(row.get("quality")).strip() for row in records if row.get("quality")}, key=lambda x: (int(''.join(c for c in x if c.isdigit()) or 0), x.casefold()))
    elif kind == "season":
        values = sorted({int(row["season"]) for row in records if str(row.get("season", "")).isdigit()})
    else:
        values = sorted({int(row["episode"]) for row in records if str(row.get("episode", "")).isdigit()})
    return [None, *values]


def filter_menu_keyboard(state, kind, token, page=0):
    options = state.get(f"{kind}_options", [])
    labels = ["All"] + [str(value) for value in options[1:]]
    page_count = max(1, (len(labels) + FILTER_PAGE_SIZE - 1) // FILTER_PAGE_SIZE)
    page = max(0, min(int(page), page_count - 1))
    start = page * FILTER_PAGE_SIZE
    rows = [[InlineKeyboardButton(label[:64], callback_data=f"resultfilter:{kind}:{token}:{index}")]
            for index, label in enumerate(labels[start:start + FILTER_PAGE_SIZE], start=start)]
    if page_count > 1:
        rows.append([
            InlineKeyboardButton("‹ Previous", callback_data=f"resultfilterpage:{kind}:{token}:{page - 1}"),
            InlineKeyboardButton("Next ›", callback_data=f"resultfilterpage:{kind}:{token}:{page + 1}"),
        ])
    rows.append([InlineKeyboardButton("Back to files", callback_data=f"resultpage:{token}:{state.get('page', 0)}")])
    return InlineKeyboardMarkup(rows), page


async def result_page(state, token, page):
    pairs = _filtered_pairs(state)
    page = max(0, min(int(page), max(0, (len(pairs) - 1) // PAGE_SIZE)))
    state["page"] = page
    filters_text = await get_text_filters(store)
    rows = [
        [InlineKeyboardButton("Send All", callback_data=f"sendall:{token}")],
        [InlineKeyboardButton("Select Quality", callback_data=f"filtermenu:quality:{token}"),
         InlineKeyboardButton("Select Season", callback_data=f"filtermenu:season:{token}"),
         InlineKeyboardButton("Select Episode", callback_data=f"filtermenu:episode:{token}")],
    ]
    start = page * PAGE_SIZE
    for index, record in pairs[start:start + PAGE_SIZE]:
        rows.append([InlineKeyboardButton(file_result_label(record, filters_text), callback_data=f"resultfile:{token}:{index}")])
    rows.append([
        InlineKeyboardButton("‹ Back", callback_data=f"resultpage:{token}:{page - 1}"),
        InlineKeyboardButton("Next ›", callback_data=f"resultpage:{token}:{page + 1}"),
    ])
    selected = ", ".join(f"{name} {state[name]}" for name in ("quality", "season", "episode") if state.get(name) is not None)
    total = len(pairs)
    text = f"Files {start + 1 if total else 0}–{min(start + PAGE_SIZE, total)} of {total}."
    if selected:
        text += f" Filters: {selected}."
    return text, InlineKeyboardMarkup(rows)

async def _reserve_delivery(uid,limit):
    day=datetime.now(timezone.utc).date().isoformat(); path=f'usage_stats/daily_deliveries/{uid}'
    def update(current):
        current=current if isinstance(current,dict) and current.get('date')==day else {'date':day,'count':0}
        current=dict(current); count=int(current.get('count',0))
        if limit is not None and count>=limit: current['blocked']=True; return current
        current['count']=count+1; current.pop('blocked',None); return current
    row=await store.transaction(path,update)
    return row, not bool((row or {}).get('blocked'))


async def deliver_search_in_pm(client, message, query):
    """Run a search in PM and show the result buttons there (files in PM)."""
    query = str(query or "").strip()
    if len(query) < 2 or len(query) > 120:
        return await message.reply_text("Send a title with at least 2 characters to search.")
    metrics = _search_metrics(query, message)
    status = await message.reply_text("🔎 Searching...")
    try:
        _background(touch_user(message.from_user), "user activity update")
        lookup_started = time.perf_counter()
        candidates = await _cached_candidates(query, metrics)
        metrics["processing_ms"] = max(0.0, (time.perf_counter() - lookup_started) * 1000 - metrics["database_ms"])
        rank_started = time.perf_counter()
        matches = rank(query, candidates, limit=100)
        files = [item for item in matches if isinstance(item, dict) and (item.get("file_unique_id") or item.get("id"))]
        metrics["processing_ms"] += (time.perf_counter() - rank_started) * 1000
        _background(store.push(
            f'search_history/{message.from_user.id}',
            {'query': query, 'search_type': 'series', 'created_at': _timestamp(), 'result_count': len(matches)},
        ), "search history write")
        if not files:
            response_started = time.perf_counter()
            result = await status.edit_text(
                not_found_text(query), reply_markup=google_search_keyboard(query), parse_mode=ParseMode.DISABLED
            )
            metrics["telegram_ms"] = (time.perf_counter() - response_started) * 1000
            _log_search(metrics, "not_found")
            return result
        # Send the metadata card first, then a dedicated paginated file-controls
        # message immediately below it. Keeping controls in a text message ensures
        # all existing callbacks can continue using edit_text during pagination.
        await _send_tmdb_card(message._client, message.chat.id, query)
        token = _selection(message.from_user.id, files, query, query)
        text, keyboard = await result_page(SELECTIONS[(message.from_user.id, token)], token, 0)
        response_started = time.perf_counter()
        try:
            await status.delete()
        except Exception:
            pass
        result = await message._client.send_message(
            message.chat.id,
            f"Results for “{query}” — {len(files)} found.\n{text}",
            reply_markup=keyboard,
            parse_mode=ParseMode.DISABLED,
        )
        metrics["telegram_ms"] = (time.perf_counter() - response_started) * 1000
        _log_search(metrics, "results")
        return result
    except Exception as exc:
        log.warning("PM search failed (%s)", type(exc).__name__, exc_info=True)
        response_started = time.perf_counter()
        try:
            result = await status.edit_text("Search is temporarily unavailable. Please try again.")
        except Exception:
            result = None
        metrics["telegram_ms"] = (time.perf_counter() - response_started) * 1000
        _log_search(metrics, "temporary_error")
        return result

async def _undo_delivery(uid):
    day=datetime.now(timezone.utc).date().isoformat(); path=f'usage_stats/daily_deliveries/{uid}'
    def undo(current):
        if not isinstance(current,dict) or current.get('date')!=day:return current
        current=dict(current); current['count']=max(0,int(current.get('count',0))-1);return current
    await store.transaction(path,undo)
async def _limit_for(uid):
    sub=await get_subscription(uid) or {}; premium=await is_premium(uid)
    plan=str(sub.get('plan','FREE')).upper().replace('_',' ')
    if not premium:plan='FREE'
    if plan == 'PRO MAX': plan = 'ULTRA'
    defaults={'FREE':5,'PRO':5000,'PRO MAX':None,'ULTRA':None}
    key = 'pro_max' if plan == 'ULTRA' else plan.lower()
    raw = await store.get(f'settings/{key}_limit')
    if raw is None:return plan,defaults.get(plan,10)
    if str(raw).casefold() in ('unlimited','none'):return plan,None
    return plan,max(0,int(raw))
async def _send_all_limit(uid):
    plan, _ = await _limit_for(uid)
    key = "pro_max" if plan == "ULTRA" else plan.lower().replace(" ", "_")
    raw = await store.get(f"settings/{key}_send_all_limit")
    if raw is None:
        return {"FREE": 0, "PRO": 5, "PRO MAX": None, "ULTRA": None}.get(plan, 0)
    if str(raw).casefold() in {"unlimited", "none"}:
        return None
    return max(0, int(raw))


async def _reserve_send_all(uid, limit, requested):
    day = datetime.now(timezone.utc).date().isoformat()
    path = f"usage_stats/daily_send_all/{uid}"
    def reserve(current):
        current = current if isinstance(current, dict) and current.get("date") == day else {"date": day, "count": 0}
        current = dict(current)
        used = int(current.get("count", 0))
        amount = max(0, int(requested)) if limit is None else max(0, min(int(requested), int(limit) - used))
        current["count"] = used + amount
        current["reserved"] = amount
        return current
    result = await store.transaction(path, reserve)
    return int((result or {}).get("reserved", 0))


async def _undo_send_all(uid, amount):
    if not amount:
        return
    day = datetime.now(timezone.utc).date().isoformat()
    path = f"usage_stats/daily_send_all/{uid}"
    def undo(current):
        if not isinstance(current, dict) or current.get("date") != day:
            return current
        current = dict(current)
        current["count"] = max(0, int(current.get("count", 0)) - int(amount))
        return current
    await store.transaction(path, undo)


async def _send_all_delivery(client, query, records):
    uid = query.from_user.id
    if uid in BULK:
        return await query.answer("A delivery is already running.", show_alert=True)
    BULK.add(uid)
    reserved = 0
    delivered = 0
    try:
        limit = await _send_all_limit(uid)
        reserved = await _reserve_send_all(uid, limit, len(records))
        if reserved <= 0:
            return await query.answer("Your plan’s daily send-all limit has been reached or is disabled.", show_alert=True)
        selected = records[:reserved]
        if len(selected) < len(records):
            await query.answer(f"Your daily send-all allowance is {reserved} file(s); sending those now.")
        else:
            await query.answer(f"Sending {len(selected)} files sequentially.")
        failed = 0
        for record in selected:
            ok, _ = await _deliver(client, query, record)
            delivered += int(ok)
            failed += int(not ok)
            await asyncio.sleep(1.2)
        await query.message.reply_text(f"Send All finished. Delivered: {delivered}; failed or limited: {failed}.")
    finally:
        if reserved > delivered:
            await _undo_send_all(uid, max(0, reserved - delivered))
        BULK.discard(uid)


async def _unjoined_force_channels(client, user_id):
    channels = await store.get("force_sub_channels") or {}
    missing = []
    for cid, channel in channels.items():
        if not isinstance(channel, dict) or not channel.get("enabled", True):
            continue
        try:
            channel_id = int(channel.get("channel_id", cid))
            # After a restart Pyrogram's peer cache is empty, so a bare-ID
            # membership check can fail even when the user has joined and the
            # bot is still an admin. Warm the peer and retry once.
            member = await call_with_peer_warmup(
                client, channel_id,
                lambda: client.get_chat_member(channel_id, int(user_id)),
            )
            raw_status = getattr(member, "status", "")
            status = str(getattr(raw_status, "value", raw_status)).strip().lower().rsplit(".", 1)[-1]
            is_restricted_member = status == "restricted" and bool(getattr(member, "is_member", False))
            if status not in {"member", "administrator", "owner", "creator"} and not is_restricted_member:
                missing.append((str(cid), channel))
        except Exception as exc:
            # Telegram reports USER_NOT_PARTICIPANT for a genuine non-member.
            # Other errors mean the bot cannot verify membership (usually the bot
            # is not an admin, or the configured private channel is inaccessible).
            if type(exc).__name__.lower() == "usernotparticipant":
                missing.append((str(cid), channel))
            else:
                log.warning("Force-sub membership check failed for channel %s (%s)", cid, type(exc).__name__)
                missing.append((str(cid), {**channel, "_check_error": True}))
    return missing


def _force_sub_join_link(channel):
    link = str(channel.get("invite_link") or "").strip()
    if link:
        if link.startswith("t.me/"):
            return "https://" + link
        return link
    username = str(channel.get("username") or "").strip()
    if username.startswith(("https://t.me/", "http://t.me/", "t.me/")):
        return "https://t.me/" + username.split("t.me/", 1)[1].lstrip("@/")
    username = username.lstrip("@")
    if username and re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        return "https://t.me/" + username
    return None


async def _deliver_after_force_join(client, query, records, *, send_all=False):
    missing = await _unjoined_force_channels(client, query.from_user.id)
    if not missing:
        return False
    token = uuid.uuid4().hex[:8]
    PENDING_DELIVERIES[(query.from_user.id, token)] = {
        "records": records, "created": time.time(), "send_all": send_all
    }
    buttons = []
    check_failed = False
    for cid, channel in missing:
        if channel.get("_check_error"):
            check_failed = True
        link = _force_sub_join_link(channel)
        if link:
            buttons.append([InlineKeyboardButton("Join " + str(channel.get("title", "required channel"))[:45], url=link)])
    buttons.append([InlineKeyboardButton("Check again", callback_data=f"fscheck:{token}")])
    await query.message.reply_text(
        ("Join main channels to get files\n\nI could not verify membership in one or more required channels. The bot must be an administrator in each channel and must be able to access it. Ask the channel owner/admin to check bot permissions, then tap ‘Check again’." if check_failed else "Join main channels to get files\n\nPlease join the required channel(s), then tap ‘Check again’ to receive the file."),
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    return True


def _source_reference(record):
    channel = record.get("source_channel_id")
    message_id = record.get("source_message_id")
    sources = record.get("sources") or []
    if isinstance(sources, dict):
        sources = list(sources.values())
    for source in sources:
        if not isinstance(source, dict):
            continue
        channel = channel if channel is not None else source.get("channel_id", source.get("source_channel_id"))
        message_id = message_id if message_id is not None else source.get("message_id", source.get("source_message_id"))
        if channel is not None and message_id is not None:
            break
    return channel, message_id


def _source_file_id(record):
    file_id = record.get("file_id")
    if file_id:
        return file_id
    sources = record.get("sources") or []
    if isinstance(sources, dict):
        sources = list(sources.values())
    for source in sources:
        if isinstance(source, dict) and source.get("file_id"):
            return source["file_id"]
    return None


def _contains_delivered_media(message):
    return message is not None and any(
        getattr(message, media_type, None) is not None
        for media_type in ("document", "video", "audio")
    )


async def _deliver(client,query,record):
    uid=query.from_user.id
    user=await get_user(uid) or {}
    if user.get('status')=='banned':return False,'This account is unavailable.'
    plan,limit=await _limit_for(uid)
    _,reserved=await _reserve_delivery(uid,limit)
    if not reserved:return False,f'Daily {plan} delivery allowance reached.'
    try:
        caption = record.get("caption")
        if caption is None:
            sources = record.get("sources") or []
            caption = sources[0].get("caption", "") if sources and isinstance(sources[0], dict) else ""
        has_existing_caption = bool(str(caption or "").strip())
        text_filters = await get_text_filters(store)
        caption = remove_filtered_text(caption, text_filters)
        if not has_existing_caption:
            caption = remove_filtered_text(delivery_filename(record), text_filters)
        file_id = _source_file_id(record)
        channel, message_id = _source_reference(record)
        delivery_error = None
        delivered = None

        # Cached file IDs survive missing/old source-message references and
        # avoid Pyrogram's empty-message copy behavior. Verify the returned
        # Telegram message actually contains media before treating it as sent.
        delivery_chat_id = int(uid)
        if file_id:
            try:
                delivered = await client.send_cached_media(delivery_chat_id, file_id, caption=caption or "", parse_mode=ParseMode.DISABLED)
                if not _contains_delivered_media(delivered):
                    raise RuntimeError("Telegram returned no media for cached file ID")
            except FloodWait as exc:
                await asyncio.sleep(min(int(exc.value) + 1, 120))
                try:
                    delivered = await client.send_cached_media(delivery_chat_id, file_id, caption=caption or "", parse_mode=ParseMode.DISABLED)
                    if not _contains_delivered_media(delivered):
                        raise RuntimeError("Telegram returned no media for cached file ID")
                except Exception as retry_exc:
                    delivery_error = retry_exc
            except Exception as exc:
                delivery_error = exc

        if not _contains_delivered_media(delivered) and channel is not None and message_id is not None:
            try:
                delivered = await call_with_peer_warmup(
                    client, int(channel),
                    lambda: client.copy_message(delivery_chat_id, int(channel), int(message_id), caption=caption, parse_mode=ParseMode.DISABLED),
                )
                if not _contains_delivered_media(delivered):
                    raise RuntimeError("Telegram returned no media when copying the source message")
            except FloodWait as exc:
                await asyncio.sleep(min(int(exc.value) + 1, 120))
                try:
                    delivered = await call_with_peer_warmup(
                        client, int(channel),
                        lambda: client.copy_message(delivery_chat_id, int(channel), int(message_id), caption=caption, parse_mode=ParseMode.DISABLED),
                    )
                    if not _contains_delivered_media(delivered):
                        raise RuntimeError("Telegram returned no media when copying the source message")
                except Exception as retry_exc:
                    delivery_error = retry_exc
            except Exception as exc:
                delivery_error = exc

        if not _contains_delivered_media(delivered):
            if type(delivery_error).__name__.lower() in ("userisblocked", "inputuserdeactivated", "peeridinvalid", "usernotparticipant"):
                raise delivery_error
            if channel is None or message_id is None:
                raise RuntimeError("Source message reference and usable cached file ID are both missing") from delivery_error
            raise RuntimeError("Telegram did not return a media message from either delivery method") from delivery_error
        auto_delete_delay = None
        scheduling_failed = False
        try:
            raw_delay = await store.get("settings/auto_delete_seconds")
            delay = DEFAULT_AUTO_DELETE_SECONDS if raw_delay in (None, "") else int(raw_delay)
            if delay and 0 < delay <= 48 * 60 * 60:
                await schedule_message(delivered, delay)
                auto_delete_delay = delay
        except Exception as exc:
            # Successful delivery must remain successful if optional scheduling fails.
            scheduling_failed = True
            log.warning("Could not schedule delivered file auto-delete for user %s (%s)", uid, type(exc).__name__)
        if auto_delete_delay:
            notice = f"This file will be automatically deleted after {_duration_label(auto_delete_delay)}."
        elif scheduling_failed:
            notice = "Automatic deletion could not be scheduled; this file may not be deleted automatically."
        else:
            notice = "This file will not be automatically deleted."
        try:
            await client.send_message(delivery_chat_id, notice, parse_mode=ParseMode.DISABLED)
        except Exception as exc:
            # The file has already been delivered; a failed notice must not undo success.
            log.warning("Could not send file expiry notice to user %s (%s)", uid, type(exc).__name__)
        await store.push(f'recently_viewed/{uid}',{'file_unique_id':_key(record),'title':record.get('series_name'),'viewed_at':_timestamp()})
        await store.push(f'usage_stats/user_deliveries/{uid}',{'file_unique_id':_key(record),'created_at':_timestamp(),'plan':plan})
        return True,'Sent'
    except Exception as exc:
        await _undo_delivery(uid)
        if type(exc).__name__.lower() in ("userisblocked", "inputuserdeactivated"):
            await store.update(f"users/{uid}", {"status": "blocked", "blocked_at": _timestamp()})
        if type(exc).__name__.lower() in ("userisblocked", "inputuserdeactivated", "peeridinvalid", "usernotparticipant"):
            return False, "I couldn't message you privately. Open the bot and tap /start first, then request the file again."
        if type(exc).__name__.lower() in ('filereferenceexpired','messageidinvalid','messageidnotfound'):
            await store.update(f"files/{_key(record)}",{'availability':'unavailable','delivery_error':type(exc).__name__,'checked_at':_timestamp()})
        return False,'Telegram could not access the source file. Ask an admin to re-index it.'


async def deliver_group_file_in_pm(client, message, file_unique_id):
    """Deliver one group-selected result after its /start link opens the PM."""
    if not getattr(message, "from_user", None):
        return await message.reply_text("Open the file link in a private chat with the bot.")
    try:
        record = await store.get(f"files/{str(file_unique_id)}")
    except Exception:
        log.warning("Could not load selected file %s", file_unique_id, exc_info=True)
        record = None
    if not isinstance(record, dict):
        return await message.reply_text("This file is no longer available. Please search again in the group.")

    class StartDeliveryQuery:
        """Small adapter so existing force-sub and delivery policy is reused."""
        def __init__(self, source_message):
            self.from_user = source_message.from_user
            self.message = source_message

        async def answer(self, text=None, show_alert=False):
            # A /start update has no callback alert; the force-sub helper has
            # already sent the actionable instructions to this PM.
            return None

    query = StartDeliveryQuery(message)
    if await _deliver_after_force_join(client, query, [record]):
        return None
    ok, result = await _deliver(client, query, record)
    if not ok:
        return await message.reply_text(result)
    return result

def register(app):
    @app.on_message(filters.command('searchhistory'))
    async def search_history(_, message):
        if not message.from_user:return
        data=await store.get(f'search_history/{message.from_user.id}') or {}
        rows=sorted((v for v in data.values() if isinstance(v,dict)),key=lambda x:x.get('created_at',''),reverse=True)[:10]
        await message.reply_text('Recent searches:\n'+'\n'.join(f"• {x.get('query','')}" for x in rows) if rows else 'No saved search history.')
    @app.on_message(filters.command('clearhistory'))
    async def clear_history(_, message):
        if not message.from_user:return
        await store.delete(f'search_history/{message.from_user.id}');await message.reply_text('Your search history was cleared.')
    @app.on_message(filters.command('recent'))
    async def recently_viewed(_, message):
        if not message.from_user:return
        data=await store.get(f'recently_viewed/{message.from_user.id}') or {}
        rows=sorted((v for v in data.values() if isinstance(v,dict)),key=lambda x:x.get('viewed_at',''),reverse=True)[:10]
        await message.reply_text('Recently viewed:\n'+'\n'.join(f"• {x.get('title','Series')}" for x in rows) if rows else 'Nothing viewed recently.')

    @app.on_message(filters.text & ~filters.command([
        'start','menu','help','admin','channels','listchannels','addchannel','request','myrequests','request_queue',
        'history','save_db','history_status','history_cancel','history_resume','history_logs','searchhistory','clearhistory',
        'recent','myplan','mystats','about','language','plans','premium','admin_url','activate','givepro','givepromax',
        'remove_premium','referral','referrals','admin_status','admin_health','admin_indexing','admin_retry_index',
        'admin_channel_remove','admin_db_settings','admin_db_clear','admin_db_delete','admin_bot_settings',
        'admin_auto_delete','admin_maintenance','admin_maintenance_on','admin_maintenance_off','admin_log_channel',
        'admin_log_set','admin_log_remove','admin_force_sub','admin_force_add','admin_force_remove','admin_premium',
        'admin_activate','admin_prices','admin_set_price','admin_limits','admin_set_limit','admin_premium_users',
        'admin_set_expiry','admin_filters','admin_filter_add','admin_filter_remove','admin_cancel','admin_add','admin_remove','admin_list'
    ]))
    async def search_titles(_, message):
        if not message.from_user:
            return
        query = message.text.strip()
        if len(query) < 2 or len(query) > 120:
            return
        metrics = _search_metrics(query, message)
        searching_message = await message.reply_text("🔎 Searching...")
        try:
            _background(touch_user(message.from_user), "user activity update")
            lookup_started = time.perf_counter()
            candidates = await _cached_candidates(query, metrics)
            metrics["processing_ms"] = max(0.0, (time.perf_counter() - lookup_started) * 1000 - metrics["database_ms"])
            rank_started = time.perf_counter()
            matches = rank(query, candidates, limit=100)
            files = [item for item in matches if isinstance(item, dict) and (item.get("file_unique_id") or item.get("id"))]
            metrics["processing_ms"] += (time.perf_counter() - rank_started) * 1000
            _background(store.push(
                f'search_history/{message.from_user.id}',
                {'query': query, 'search_type': 'series', 'created_at': _timestamp(), 'result_count': len(matches)},
            ), "search history write")
            if not files:
                response_started = time.perf_counter()
                result = await searching_message.edit_text(
                    not_found_text(query), reply_markup=google_search_keyboard(query), parse_mode=ParseMode.DISABLED
                )
                metrics["telegram_ms"] = (time.perf_counter() - response_started) * 1000
                _log_search(metrics, "not_found")
                return result

            # Group and private searches use the same inline selector.  The
            # callback state is bound to the searching user's Telegram ID;
            # file delivery itself is always sent to that user's private chat
            # by _deliver(), never into the group.
            # Add IMDb poster/details above the normal paginated file buttons.
            await _send_tmdb_card(_, message.chat.id, query)
            token = _selection(message.from_user.id, files, query, query)
            processing_started = time.perf_counter()
            state = SELECTIONS[(message.from_user.id, token)]
            text, keyboard = await result_page(state, token, 0)
            if not is_private_chat(message):
                bot_username = await _bot_username(_)
                if bot_username:
                    keyboard = InlineKeyboardMarkup(
                        list(keyboard.inline_keyboard) + [[InlineKeyboardButton(
                            "📩 Open bot to receive files",
                            url=f"https://t.me/{bot_username}?start=group_delivery",
                        )]]
                    )
            metrics["processing_ms"] += (time.perf_counter() - processing_started) * 1000
            response_started = time.perf_counter()
            # Keep the TMDb poster/details as its own media card and put the
            # interactive file selectors directly underneath in a text message.
            # Existing pagination/filter/send-all callbacks therefore remain intact.
            try:
                await searching_message.delete()
            except Exception:
                pass
            result = await _.send_message(
                message.chat.id,
                f'Results for “{query}” — {len(files)} found.\n{text}\n'
                "Choose season, episode, quality, or Send All here. Selected files are delivered only in the bot's private chat.",
                reply_markup=keyboard,
                parse_mode=ParseMode.DISABLED,
            )
            metrics["telegram_ms"] = (time.perf_counter() - response_started) * 1000
            _log_search(metrics, "results")
            return result
        except Exception as exc:
            log.warning("%s search failed (%s)", "Private" if is_private_chat(message) else "Group", type(exc).__name__, exc_info=True)
            response_started = time.perf_counter()
            try:
                result = await searching_message.edit_text("Search is temporarily unavailable. Please try again.")
            except Exception:
                result = None
            metrics["telegram_ms"] = (time.perf_counter() - response_started) * 1000
            _log_search(metrics, "temporary_error")
            return result


    @app.on_callback_query(filters.regex(r"^resultpage:([a-f0-9]{8}):(-?\d{1,4})$"))
    async def paginate_results(_, query):
        token, page = query.matches[0].group(1), int(query.matches[0].group(2))
        state = SELECTIONS.get((query.from_user.id, token))
        if not state:return await query.answer("Search expired. Search again.", show_alert=True)
        max_page = max(0, (len(_filtered_pairs(state)) - 1) // PAGE_SIZE)
        if page < 0:
            return await query.answer("You are already on the first page.")
        if page > max_page:
            return await query.answer("No more files. You are on the last page.")
        text, keyboard = await result_page(state, token, page)
        await query.message.edit_text(text, reply_markup=keyboard)
        await query.answer()

    @app.on_callback_query(filters.regex(r"^resultfile:([a-f0-9]{8}):(\d{1,3})$"))
    async def deliver_result_file(_, query):
        token, index = query.matches[0].group(1), int(query.matches[0].group(2))
        state = SELECTIONS.get((query.from_user.id, token))
        if not state or index >= len(state.get("records", [])):
            return await query.answer("Search expired. Search again.", show_alert=True)
        record = state["records"][index]
        if (index, record) not in _filtered_pairs(state):
            return await query.answer("This file is outside the selected filters.", show_alert=True)
        if await _deliver_after_force_join(app, query, [record]):
            return await query.answer("Join the required channel first.", show_alert=True)
        ok, text = await _deliver(app, query, record)
        await query.answer(text, show_alert=not ok)

    @app.on_callback_query(filters.regex(r"^filtermenu:(quality|season|episode):([a-f0-9]{8})$"))
    async def open_result_filter(_, query):
        kind, token = query.matches[0].group(1), query.matches[0].group(2)
        state = SELECTIONS.get((query.from_user.id, token))
        if not state:return await query.answer("Search expired. Search again.", show_alert=True)
        options = result_filter_options(state, kind)
        state[f"{kind}_options"] = options
        keyboard, _ = filter_menu_keyboard(state, kind, token)
        await query.message.edit_text(f"Select {kind}:", reply_markup=keyboard)
        await query.answer()

    @app.on_callback_query(filters.regex(r"^resultfilterpage:(quality|season|episode):([a-f0-9]{8}):(\d{1,2})$"))
    async def paginate_result_filter(_, query):
        kind, token, page = query.matches[0].group(1), query.matches[0].group(2), int(query.matches[0].group(3))
        state = SELECTIONS.get((query.from_user.id, token))
        if not state or not state.get(f"{kind}_options"):
            return await query.answer("Filter expired. Try again.", show_alert=True)
        keyboard, actual_page = filter_menu_keyboard(state, kind, token, page)
        if actual_page != page:
            return await query.answer("No more filter options.")
        await query.message.edit_text(f"Select {kind} (page {page + 1}):", reply_markup=keyboard)
        await query.answer()

    @app.on_callback_query(filters.regex(r"^resultfilter:(quality|season|episode):([a-f0-9]{8}):(\d{1,3})$"))
    async def apply_result_filter(_, query):
        kind, token, index = query.matches[0].group(1), query.matches[0].group(2), int(query.matches[0].group(3))
        state = SELECTIONS.get((query.from_user.id, token))
        options = (state or {}).get(f"{kind}_options", [])
        if not state or index >= len(options):return await query.answer("Filter expired. Try again.", show_alert=True)
        state[kind] = options[index]
        if kind == "season":
            state["episode"] = None
        state["page"] = 0
        text, keyboard = await result_page(state, token, 0)
        await query.message.edit_text(text, reply_markup=keyboard)
        await query.answer("Filter applied")

    @app.on_callback_query(filters.regex(r"^sendall:([a-f0-9]{8})$"))
    async def send_all_search_results(_, query):
        uid, token = query.from_user.id, query.matches[0].group(1)
        state = SELECTIONS.get((uid, token))
        if not state:return await query.answer("Search expired.", show_alert=True)
        selected = [record for _, record in _filtered_pairs(state)]
        if not selected:return await query.answer("No files match the selected filters.", show_alert=True)
        if await _deliver_after_force_join(app, query, selected, send_all=True):
            return await query.answer("Join the required channel first.", show_alert=True)
        await _send_all_delivery(app, query, selected)

    @app.on_callback_query(filters.regex(r"^movie:([a-f0-9]{8})$"))
    async def choose_movie(_, query):
        token=query.matches[0].group(1); state=SELECTIONS.get((query.from_user.id,token))
        if not state:return await query.answer("Search expired. Search again.",show_alert=True)
        if len(state["records"]) == 1:
            rows=[[InlineKeyboardButton("Get movie file",callback_data=f"mfile:{token}:0")]]
        else:
            rows=[[InlineKeyboardButton(f"Copy #{i+1} · {r.get('quality') or 'Unknown quality'}",callback_data=f"mfile:{token}:{i}")] for i,r in enumerate(state["records"][:20])]
        await query.message.edit_text(f"{state['series']} — select a file:",reply_markup=InlineKeyboardMarkup(rows));await query.answer()

    @app.on_callback_query(filters.regex(r"^mfile:([a-f0-9]{8}):(\d{1,2})$"))
    async def deliver_movie(_, query):
        token=query.matches[0].group(1); index=int(query.matches[0].group(2)); state=SELECTIONS.get((query.from_user.id,token))
        if not state or index>=len(state["records"]):return await query.answer("Selection expired. Search again.",show_alert=True)
        record=state["records"][index]
        if await _deliver_after_force_join(app,query,[record]):return await query.answer("Join the required channel first.",show_alert=True)
        ok,text=await _deliver(app,query,record);await query.answer(text,show_alert=not ok)

    @app.on_callback_query(filters.regex(r'^series:([a-f0-9]{8})$'))
    async def choose_series(_,query):
        token=query.matches[0].group(1);state=SELECTIONS.get((query.from_user.id,token))
        if not state:return await query.answer('Search expired. Search again.',show_alert=True)
        seasons=available_seasons(state['records'])
        if not seasons:return await query.answer('Season metadata is missing for this series.',show_alert=True)
        rows=[[InlineKeyboardButton(f'SEASON {s}',callback_data=f'season:{token}:{s}')] for s in seasons]
        await query.message.edit_text(f"{state['series']}\nAvailable seasons:",reply_markup=InlineKeyboardMarkup(rows));await query.answer()

    @app.on_callback_query(filters.regex(r'^season:([a-f0-9]{8}):(\d{1,3})$'))
    async def choose_season(_,query):
        token=query.matches[0].group(1);season=int(query.matches[0].group(2));state=SELECTIONS.get((query.from_user.id,token))
        if not state:return await query.answer('Search expired. Search again.',show_alert=True)
        episodes=available_episodes(state['records'],season)
        rows=[[InlineKeyboardButton(f'EPISODE {e}',callback_data=f'episode:{token}:{season}:{e}')] for e in episodes]
        bulk_limit = await _send_all_limit(query.from_user.id)
        if bulk_limit is None or bulk_limit > 0:rows.append([InlineKeyboardButton('SEND ALL · SEASON',callback_data=f'all:{token}:{season}')])
        await query.message.edit_text(f"{state['series']} — Season {season}\nAvailable episodes:",reply_markup=InlineKeyboardMarkup(rows));await query.answer()

    @app.on_callback_query(filters.regex(r'^episode:([a-f0-9]{8}):(\d{1,3}):(\d{1,4})$'))
    async def choose_episode(_,query):
        token=query.matches[0].group(1);season=int(query.matches[0].group(2));episode=int(query.matches[0].group(3));state=SELECTIONS.get((query.from_user.id,token))
        if not state:return await query.answer('Search expired. Search again.',show_alert=True)
        qualities=available_qualities(state['records'],season,episode)
        if not qualities:return await query.answer('No quality options are available.',show_alert=True)
        state.update({'season':season,'episode':episode,'qualities':qualities})
        rows=[[InlineKeyboardButton(q,callback_data=f'quality:{token}:{i}')] for i,q in enumerate(qualities)]
        await query.message.edit_text(f"{state['series']} — S{season:02d}E{episode:02d}\nSelect quality:",reply_markup=InlineKeyboardMarkup(rows));await query.answer()

    @app.on_callback_query(filters.regex(r'^quality:([a-f0-9]{8}):(\d{1,2})$'))
    async def choose_quality(_,query):
        token=query.matches[0].group(1);index=int(query.matches[0].group(2));state=SELECTIONS.get((query.from_user.id,token))
        if not state or index>=len(state.get('qualities',[])):return await query.answer('Selection expired. Search again.',show_alert=True)
        quality=state['qualities'][index];records=select_records(state['records'],state['season'],state['episode'],quality)
        if not records:return await query.answer('This quality is no longer available.',show_alert=True)
        if await _deliver_after_force_join(app,query,[records[0]]):return await query.answer('Join the required channel first.',show_alert=True)
        ok,text=await _deliver(app,query,records[0]);await query.answer(text,show_alert=not ok)

    @app.on_callback_query(filters.regex(r'^all:([a-f0-9]{8}):(\d{1,3})$'))
    async def send_all_season(_,query):
        uid=query.from_user.id
        if uid in BULK:return await query.answer('A delivery is already running.',show_alert=True)
        token=query.matches[0].group(1);season=int(query.matches[0].group(2));state=SELECTIONS.get((uid,token))
        if not state:return await query.answer('Selection expired.',show_alert=True)
        selected=select_records(state['records'],season=season)
        if await _deliver_after_force_join(app,query,selected,send_all=True):return await query.answer('Join the required channel first.',show_alert=True)
        await _send_all_delivery(app,query,selected)

    @app.on_callback_query(filters.regex(r"^fscheck:([a-f0-9]{8})$"))
    async def verify_force_join(_, query):
        token = query.matches[0].group(1)
        key = (query.from_user.id, token)
        pending = PENDING_DELIVERIES.get(key)
        if not pending or time.time() - pending.get("created", 0) > 600:
            PENDING_DELIVERIES.pop(key, None)
            return await query.answer("This request expired. Search and select the file again.", show_alert=True)
        missing = await _unjoined_force_channels(app, query.from_user.id)
        if missing:
            return await query.answer("You still need to join every required channel.", show_alert=True)
        PENDING_DELIVERIES.pop(key, None)
        records = pending["records"]
        if pending.get("send_all"):
            return await _send_all_delivery(app, query, records)
        await query.answer("Membership confirmed. Sending…")
        if len(records) == 1:
            ok, text = await _deliver(app, query, records[0])
            if not ok:
                await query.message.reply_text(text)
        else:
            delivered = failed = 0
            for record in records:
                ok, _ = await _deliver(app, query, record)
                delivered += int(ok)
                failed += int(not ok)
                await asyncio.sleep(1.2)
            await query.message.reply_text(f"Send All finished. Delivered: {delivered}; failed or limited: {failed}.")

    @app.on_callback_query(filters.regex(r'^file:([A-Za-z0-9_-]{1,45})$'))
    async def deliver_legacy_file(_,query):
        uid=query.matches[0].group(1);record=await store.get(f'files/{uid}')
        if not isinstance(record,dict):return await query.answer('This file is no longer indexed.',show_alert=True)
        if await _deliver_after_force_join(app,query,[record]):return await query.answer('Join the required channel first.',show_alert=True)
        ok,text=await _deliver(app,query,record);await query.answer(text,show_alert=not ok)
