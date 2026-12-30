# Grok Drama Search Bot

Python 3.11.11 · Pyrogram · MongoDB Atlas · aiohttp · Render

This is the Grok Drama Search Bot, a MongoDB-based Telegram media index and search bot. The code now includes protected MongoDB initialization, user profiles, multi-channel live indexing, filename parsing, bounded title lookup, file delivery by copying a source Telegram message, search/recent history, request review, referral attribution, subscription activation, channel management, checkpointed history scan commands, persistent scheduler primitives, and `/health` plus `/ready` endpoints.

The `/admin` panel includes plan activation with confirmation and user notification, INR pricing and tier-limit editors, premium-user expiry updates, database-channel management, force-subscription controls, text filters, and bot status counts. The bot automatically indexes new files posted to configured channels, shows searchable files ten at a time, and provides Send All plus quality/season/episode filters. It checks required channel membership before delivery and sends an expiry notice when a premium subscription expires.

## Configuration and security


## Run locally

```sh
python3.11 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python bot.py
```

The app binds its HTTP server to `0.0.0.0:$PORT`; `/health` is liveness and `/ready` checks Telegram plus MongoDB readiness. It handles SIGTERM/SIGINT and shuts down both clients cleanly.

## User commands

- `/start` or `/menu`: register the user and open the menu.
- Send a drama title: search the bounded MongoDB title index. Up to ten matching files are shown per page as size-first buttons (for example, `[126.97MB] Merry Berry Love S01E12`); use Next/Back for more, or select quality, season or episode before selecting a file. Send All follows the plan's daily cap.
- `/myplan`: show the current plan, configured daily file limit, whether Send All is available today, and expiry date (FREE has no expiry).
- `/request <title>` and `/myrequests`: create and view media requests.
- `/searchhistory`, `/clearhistory`, and `/recent`: manage user search/recent history.
- Admins can send a Telegram channel post link directly to the bot (for example, `https://t.me/c/6069868742/134721`). After confirmation, the importer scans message IDs 1 through the linked ID in batches of 200, indexes document/video/audio files, and updates a progress message with saved, duplicate, deleted, non-media, and error counts, following the reference indexer's flow. The bot must be able to read that channel; `/history_status` reports scan counts. Existing `/history <channel>` and `/save_db` scans remain available.
- Admins can configure, change, or remove a Log Channel from `/admin` → Log channel. The bot must be an administrator with posting permission. It receives all incoming Telegram message and callback updates (including message text/captions, search queries and actor name/username/ID), plus bot startup/shutdown, new file indexes and history-scan starts/results/errors. Since message contents are forwarded, restrict access to the Log Channel to trusted administrators.
- `/plans`: view PRO and ULTRA contact options; prices configured in the admin panel are shown in INR.
- `/referral`: get a referral link and attributed signup count.
- `/help`: show command help. User menus are synced in English, Malayalam, Tamil and Hindi. The owner and configured admins receive a separate private command menu containing the admin commands; other users do not see that admin list.

## Admin commands

Owner ID, `ADMIN_IDS`, and active records in MongoDB `/admins` are authorized. `/admin` opens the admin panel. Premium → Active plan guides an admin through PRO/ULTRA, user ID, duration and Yes/No confirmation; successful activation attempts to notify the user. Premium → Edit premium price and Edit limit configure INR plan prices and FREE/PRO/ULTRA daily file and send-all limits; numeric `0` disables a limit and `unlimited` removes the cap. Premium users lists active users and lets an admin update expiry with confirmation and a user notification attempt. Database channels supports verified add-and-confirm, enable/disable and removal; new media posts are indexed automatically. Text filters → Add filter text saves a phrase that is removed from file-result buttons and copied captions; filters can be removed from the same panel. Force-subscribe channels can be managed from the same panel; the bot checks membership when a user requests a file and delivers only after verification. Status reports registered users, blocked users, indexed files, searches and deliveries. A background monitor expires due subscriptions and retries expiry notices that failed to send. The bot requires users to have started it before the admin grants a plan, so it can notify them. The Add-to-Group button opens Telegram's native group-selection flow (`?startgroup=true`); Telegram does not expose a bot API for enumerating a user's existing groups.

Admin slash commands (private command menu; owner-only commands are shown only to the configured owner):

```text
/admin · /admin_status · /admin_health · /admin_indexing · /admin_retry_index
/admin_add <telegram_user_id> · /admin_remove <telegram_user_id> · /admin_list
/addchannel <channel> · /channels · /listchannels
/history <channel_or_post_link> · /save_db · /history_status <channel>
/history_cancel <channel> · /history_resume <channel> · /history_logs <channel>
/admin_channels · /admin_addchannel <channel> · /admin_channel_enable <id> · /admin_channel_disable <id> · /admin_channel_remove <id>
/admin_db_settings · /admin_db_clear · /admin_db_delete <words>
/admin_bot_settings · /admin_auto_delete <duration|off> · /admin_maintenance · /admin_maintenance_on · /admin_maintenance_off
/admin_log_channel · /admin_log_set <channel> · /admin_log_remove
/admin_force_sub · /admin_force_add <channel_id_or_@username> [telegram_join_url] · /admin_force_remove <id>
/admin_premium · /admin_activate <pro|ultra> <user_id> <days> · /admin_prices · /admin_set_price <pro|ultra> <amount>
/admin_limits · /admin_set_limit <free|pro|ultra> <daily|send_all> <number|unlimited>
/admin_premium_users · /admin_set_expiry <user_id> <YYYY-MM-DD>
/admin_filters · /admin_filter_add <phrase> · /admin_filter_remove <key> · /admin_cancel
/request_queue · /referrals
Owner only: /admin_url <telegram_profile_url> · /activate <user_id> <pro|ultra> <days> · /givepro <user_id> <days> · /givepromax <user_id> <days> · /remove_premium <user_id>
```

The public user command menu contains only user commands: `/start`, `/menu`, `/help`, `/about`, `/myplan`, `/mystats`, `/history`, `/searchhistory`, `/clearhistory`, `/recent`, `/language`, `/plans`, `/premium`, `/request`, `/myrequests`, `/referral`. Admin commands are installed only in the private command scope of the owner and registered admins.

Bot settings also controls the auto-delete time for all other bot messages (`settings/message_delete_seconds`, buttons or `msg 30s` / `msg 5m` / `msg off` in Bot settings; default 10 seconds). Maintenance mode (`settings/maintenance_mode`) is toggled from Bot settings or the commands above: while ON, non-admin users only receive the maintenance notice and admins keep full access. In groups, search results include working inline season, episode, quality, pagination and Send All controls. Callback actions are restricted to the user who initiated that search. Individual files and Send All batches are delivered only to that user in the bot private chat; no media is posted into the group. Users should tap “Open bot to receive files” and press Start once before requesting delivery.

### Search performance and MongoDB indexing

Search reads only bounded, key-ordered projections under `/search_index/{first_character}/{normalized_title}` and `/search_tokens/{first_character}/{token}` using `order_by_key`, `start_at`, and `limit_to_first`; it does not fetch `/files` to answer a search. Search candidates are cached in process, identical simultaneous cache misses are coalesced, and successful index or catalog changes invalidate that cache. Legacy index rows can still require bounded point hydration from `/files/{id}`. Search logs include request time, chat type, truncated query, cache/coalescing status, MongoDB lookup duration, result processing, Telegram response, total duration, and outcome; they do not include a Telegram user ID. MongoDB RTDB does not expose MongoDB-style `explain()` query plans. These search reads are ordered by key, so field `.indexOn` entries do not apply to them; the existing rules retain field indexes for the other field-ordered queries. The 5-second target must still be measured against the live Render/MongoDB/Telegram infrastructure; unit tests do not establish live latency.

## MongoDB setup

Create a MongoDB Atlas cluster (or a MongoDB server), create a database user, and allow the deployment host in the Atlas Network Access list. Set `MONGODB_URI` as a Render secret and `DATABASE_NAME` (default `mf_drama_bot`). Use a least-privilege database user and never commit the URI. The application stores logical records in the `kv` collection with a unique index on `path`; MongoDB is initialized and pinged during startup. The old Firebase path layout is retained internally to keep bot feature modules compatible, but all persistence is MongoDB-backed.

### Migrating existing Firebase data
Export the Firebase Realtime Database as JSON before switching production. Run `MONGODB_URI=... DATABASE_NAME=mf_drama_bot python scripts_migrate_firebase_export.py firebase-export.json`. The importer upserts flattened paths and can be rerun. Verify record counts and search results before disabling the old Firebase project. Keep the export and URI private; do not commit either file.

## Render and GitHub

The repository's Render Web Service runs `python bot.py` with Python 3.11.11 and checks `/health`. Configure secrets in Render Environment; do not upload service-account JSON to GitHub. GitHub branch `main` is the deployed source. Keep Render environment variables server-side and rotate credentials if they are exposed.

## Tests and verification

Run `python -m compileall -q .` and `PYTHONPATH=. python -m pytest -q`. Unit tests use mocked MongoDB/Telegram interfaces where applicable. Tests run against the sandbox Python runtime (Python 3.12), not Render's Python 3.11 runtime; they do not replace live MongoDB CRUD/index or Telegram callback acceptance testing. Verify `/health` and `/ready` again after each deployment.

### MongoDB environment
- `MONGODB_URI` (required): MongoDB connection string.
- `DATABASE_NAME` (optional): database name; defaults to `mf_drama_bot`.
- `MONGO_SERVER_SELECTION_TIMEOUT_MS` (optional): connection selection timeout; defaults to 5000.
- `TMDB_API_KEY` (optional): TMDb API Key (v3 auth). Drama TV search results show a poster, year, rating, genres, season count and overview. Successful metadata is cached in MongoDB for 30 days and in memory for fast repeat lookups.
- `IMDB_API` (optional fallback): OMDb API key. When configured, searches show an IMDb poster, year, rating, genre, runtime, short plot and an IMDb link above the normal paginated file buttons. If the key is missing or the title is not found, file search works normally without an IMDb card.


## Performance and admin management

- The public Telegram command menu contains user commands only. Registered admins receive a separate private menu; the configured owner also receives owner-only admin-management and premium override commands.
- Owner-only admin management: `/admin_add <telegram_user_id>`, `/admin_remove <telegram_user_id>`, `/admin_list`. Admin permissions are stored in MongoDB `/admins`; configured `ADMIN_IDS` remain environment-managed and must be removed from Render Environment if they should lose access.
- `/admin_health` reports best-effort CPU/RAM, process uptime and MongoDB ping status. `/admin_retry_index` re-queues failed channel indexing jobs; the background worker retries a small bounded batch with exponential backoff.
- MongoDB operations retry transient connection failures only. Search keeps bounded candidate lookups, fuzzy ranking, TTL cache, request coalescing and paginated results.
