# Grok Drama Search Bot update

## Brand
- Updated user-facing branding, command descriptions, health page, logs, and Render service name to **Grok Drama Search Bot**.
- Kept the existing MongoDB database name (`mf_drama_bot`) so an existing migrated database is not silently replaced with a new empty database.

## Group search workflow
- Group and private searches now share the same inline result selector.
- Season, episode, quality, pagination, individual file selection, and Send All buttons are rendered directly in the group result message.
- Callback state is keyed to the searching Telegram user. Other group members cannot operate another user's result controls.
- File delivery remains private: selected files and Send All batches are sent to the requesting user's bot DM, never to the group.
- Added an “Open bot to receive files” deep link to help users start the bot privately before delivery.

## Validation
- `python -m compileall -q .` passed.
- Python AST and locale JSON parsing passed.
- Full pytest execution could not be completed in this environment because Pyrogram and PyMongo are not installed and package download access was unavailable.
- Live Telegram group callbacks and MongoDB Atlas operations still require deployment-side verification.
