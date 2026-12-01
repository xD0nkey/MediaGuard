# MediaGuard

MediaGuard is a Discord moderation bot that watches protected channels and detects configured prohibited content. It can report matches without deleting messages or automatically delete them. A local dashboard and Discord admin commands control protection and moderator notifications.

## Detection

- Direct and forwarded audio attachments are checked by file signature, not just filename. Supported formats are MP3, WAV, FLAC, Ogg Opus, Ogg Vorbis, and M4A.
- Enabled blocked phrases are matched in Discord embed titles, descriptions, and field values, including embeds posted by other bots. Matching is case-insensitive. MediaGuard does not fetch linked pages or call music services.
- **Filename Protection** (off by default) checks filenames against its own list of filename phrases, whatever the file type. It reads only filename metadata Discord already sends: attachment filenames and titles; file embeds whose link, image, thumbnail, or video points to a Discord attachment URL (`cdn.discordapp.com`, `media.discordapp.net`, or `cdn.discord.com` under `/attachments/<id>/<id>/<filename>`), plus that embed's title; file and media-gallery components; and Discord attachment URLs in message text, with the label of a Markdown link that points to one. Forwarded messages are checked the same way. No attachment is downloaded, no link is opened, and no extra Discord request is made, so an expired or unavailable file is still checked by name. It does **not** moderate ordinary message text: a sentence, a filename typed as plain text, an external link, or an ordinary embed title never triggers it. Matching is case-insensitive, applies Unicode NFKC normalization, ignores invisible formatting characters, and treats spaces, underscores, hyphens, and dots as separators. Each phrase has a match mode: **Contains** (the default for new phrases) matches anywhere, including inside longer words, so `prohibitedword` also matches `notprohibitedwords.png`, and broad phrases can cause false positives. **Whole Word** matches complete words only. Phrases created before match modes existed keep Whole Word. It uses the server moderation mode, protected channels, and exempt roles, and needs no extra Discord permissions or privileged intents. Edits are rechecked when Discord adds embeds or the new text adds a Discord attachment link. Other Discord UI that looks like a file but is not one of these structures is not covered. It does not apply to Historical Audio Cleanup.

## Moderation flow

Detect → apply the selected moderation mode → notify → clean up → forget. **Warn / Log Only** reports confirmed matches to the Detection channel and leaves the original message in place. **Auto Delete** deletes qualifying messages and can notify moderators after Discord confirms deletion. MediaGuard does not write new moderation-event history or retain attachment copies. Protection settings and blocked phrases remain saved locally.

## Discord admin commands

Commands are available in servers to members with **Manage Server** permission. MediaGuard checks this permission when each command runs, and replies privately. Commands use the same saved guild settings as the dashboard. Restart the bot after updating MediaGuard so it can register the commands.

| Command | What it does |
| --- | --- |
| `/protection status` | Shows the current protection, channel, notification, exemption, moderation-mode, and blocked-phrase settings. |
| `/protection enable` | Turns on message protection. |
| `/protection disable` | Turns off message protection. |
| `/protection-channels all` | Protects all relevant channels the bot can access. |
| `/protection-channels add <channel>` | Selects a text or forum channel for protection. |
| `/protection-channels remove <channel>` | Removes a selected channel. The last selected channel cannot be removed because an empty selection means all relevant channels. |
| `/protection-channels list` | Shows the selected channels or the all-channels setting. |
| `/exempt-role add <role>` | Exempts a role from audio and filename enforcement; blocked embed phrases still apply. |
| `/exempt-role remove <role>` | Removes an audio exemption. |
| `/exempt-role list` | Shows audio-exempt roles. |
| `/moderation-mode warn-only` | Reports confirmed matches without deleting the original message. Detection notifications must be enabled while protection is on. |
| `/moderation-mode auto-delete` | Requests Auto Delete. A private confirmation is required before the mode changes. |
| `/detection-notifications enable` | Turns on Detection channel reports; a Detection channel must be set first. |
| `/detection-notifications disable` | Turns off reports and clears the Detection channel, unless active Warn / Log Only protection requires reports. |
| `/detection-channel set <channel>` | Chooses a text channel where the bot can send Detection reports. |
| `/detection-channel clear` | Clears the channel when notifications are off. |
| `/unconfirmed allow` | Allows inconclusive audio without a Detection report. |
| `/unconfirmed report` | Reports inconclusive audio to the Detection channel when notifications are enabled. Inconclusive audio is never deleted. |
| `/blocked-phrase add <phrase>` | Adds and enables a phrase matched against Discord embed text. |
| `/blocked-phrase remove <phrase>` | Removes an existing blocked phrase. |
| `/blocked-phrase enable <phrase>` | Enables an existing blocked phrase. |
| `/blocked-phrase disable <phrase>` | Disables an existing blocked phrase without removing it. |
| `/blocked-phrase list` | Shows the configured phrases and whether each is enabled. |
| `/filename-protection enable` | Turns on Filename Protection. Nothing is checked until at least one filename phrase is enabled. |
| `/filename-protection disable` | Turns off Filename Protection without changing other protection. |
| `/filename-protection status` | Shows whether Filename Protection is on and how many filename phrases are active. |
| `/blocked-filename add <phrase> [match]` | Adds and enables a filename phrase. `match` is Contains (default) or Whole Word. |
| `/blocked-filename set-match <phrase> <match>` | Changes an existing filename phrase between Contains and Whole Word. |
| `/blocked-filename remove <phrase>` | Removes a filename phrase. |
| `/blocked-filename enable <phrase>` | Enables an existing filename phrase. |
| `/blocked-filename disable <phrase>` | Disables a filename phrase without removing it. |
| `/blocked-filename list` | Shows the configured filename phrases, whether each is enabled, and its match mode. |
| `/audio-formats configure` | Selects which detected audio formats are protected for live moderation and future historical scans. Changes apply only after Save. |
| `/audio-formats status` | Shows protected and excluded audio formats. |
| `/cleanup-audio scan` | Scans accessible text channels and active or archived threads, including forum posts, for protected audio; deletion requires review and three confirmations. |
| `/cleanup-audio status` | Reopens your active cleanup progress or review, or shows your last in-memory cleanup summary. |

Role and channel options use Discord's native picker. To edit a blocked phrase or its display name, use the dashboard.
All supported audio formats are protected by default. Excluding a format affects live moderation and future cleanup scans; newly supported formats are protected unless explicitly excluded.

Each server can have up to 500 blocked embed phrases and 500 filename phrases; disabled phrases count toward the limit. `/blocked-phrase list` and `/blocked-filename list` accept an optional `page` for long lists. Both phrase lists in the dashboard have a filter box for long lists.

### Bulk phrase import (dashboard only)

The **Import** button in the Blocked embed phrases and Filename Protection sections of the local dashboard adds many phrases at once. Bulk import is not available through Discord slash commands. The dashboard has no login: it only listens on this computer, so anyone or any program on this computer can use it.

- Choose a UTF-8 `.txt` file (a byte order mark is fine) up to 128 KiB, or paste the text. Phrases are separated by commas only, for example `prohibitedword, blocked phrase, unwantedword`. Spaces and line breaks around each phrase are ignored and empty entries are skipped, but a line break inside an entry is reported as invalid. A phrase cannot contain a comma. At most 2,000 entries per import.
- Each import goes into one collection: Blocked Filename Phrases or Blocked Embed Phrases. For filename phrases, choose Contains (default) or Whole Word for the new phrases.
- **Preview** shows new phrases, duplicates within the file, phrases that already exist, invalid phrases, and the remaining capacity. Nothing is saved until you confirm the import.
- Import only adds phrases. Existing phrases are never removed or changed: a disabled phrase stays disabled and keeps its match mode. Duplicates use the same normalization as adding a single phrase and are skipped.
- Every phrase is checked with the same rules as adding it individually. If any entry is invalid, or the new phrases would exceed 500, nothing is imported. Otherwise all new phrases are saved in one transaction. Import does not enable protection or change any other setting.

## Setup and running

Use Python 3.11+ and Node.js 20+ for the one-time frontend build. Create a Discord bot, enable **Message Content Intent** in the Developer Portal, and grant **View Channel** and **Manage Messages** in protected channels. If notifications are enabled, also grant **View Channel** and **Send Messages** in the Detection channel.

On Windows, from the repository folder:

```bat
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[test]"
cd web
npm ci
npm run build
cd ..
copy config.example.json config.json
copy secrets.example.env secrets.env
```

Set `discord.enabled` to `true` in `config.json`. Put the bot token in ignored `secrets.env` as `DISCORD_BOT_TOKEN=...`, or set that environment variable locally. Never commit the token. Double-click `start.bat`, then open `http://127.0.0.1:8765`. Use the Protection section to enable each guild and select channels. Stop the bot with Ctrl+C or by closing its console.

The batch file uses `.venv` when present, checks required setup, and starts the Discord bot and dashboard in one process. It does not install dependencies or rebuild the frontend. For manual startup, run `.venv\Scripts\python.exe -m mediaguard.main`.

## Development

Run backend tests with `.venv\Scripts\python.exe -m pytest -q`. Run `npm run format:check` and `npm run build` in `web/`.
