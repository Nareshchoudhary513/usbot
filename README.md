# VPS setup

This script supports Python 3.10+ on Linux. Keep your Telegram API credentials, `.env` file, and Telethon session file private.

## Install

Copy the project files to your VPS, then from the project directory:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
playwright install --with-deps chromium
nano .env
cp channels.example.json channels.json
nano channels.json
chmod 600 .env
```

Put global settings and credentials such as `API_ID`, `API_HASH`, `FILE_GROUP`, `LOG_CHANNEL`, `BYPASS_BOT`, and `RENAMERS` in `.env`. Edit `channels.json` in the project root (the same folder as `mainn.py`) for all per-source routing. Add one object for each source:

Link bypass first tries the configured `BYPASS_BOT` twice, waiting up to 60 seconds per attempt. If it does not return a labeled “bypass link”, the script falls back to `@BlazeBypassBot` for up to two attempts, spaced 30 seconds apart. A bypass link returned in a new or edited bot message is picked up and passed through the same downstream workflow.

```json
[
  {
    "source_channel": -1001111111111,
    "destination_channel": -1004444444444,
    "staging_channel": -1007777777777,
    "storage_bot": "storage_bot_one"
  },
  {
    "source_channel": -1002222222222,
    "destination_channel": -1005555555555,
    "staging_channel": -1008888888888,
    "storage_bot": "storage_bot_two"
  }
]
```

Each object is one fixed route: its source always uses the destination, staging channel, and storage bot in that same object. To add or change a channel mapping, edit only `channels.json`; use integer Telegram IDs (not quoted strings) and the storage bot username with or without `@`. Repeated destination, staging, or storage values are allowed when intentionally shared. `channels.json` is ignored by Git so your real channel routes are not published. Copy `channels.example.json` as a starting template.

Optionally add an `after_post` list to a route to forward existing Telegram messages to that route’s destination immediately after the destination post is created by the first successfully processed link. These messages are not postponed until all links finish. Each list item has a `from_channel` ID and `message_id`; list order is send order. Use the sticker message first and text message second when you want both:

```json
"after_post": [
  {"from_channel": -1007777777777, "message_id": 123},
  {"from_channel": -1007777777777, "message_id": 124}
]
```

Add this field inside that route’s object. Omit it or set it to `[]` for no extras; include one item to forward only one message. The account running the bot must be able to access the messages being forwarded.

Optionally add `notification_channel` to a route to post a redirect announcement with the same thumbnail photo after the destination post is created. The channel can be a public or private Telegram channel the bot account can publish to. The notification caption preserves the source caption text up to the first quality line (excluding the “Sample Video” section), replaces the rest with a compact quality summary and “COMPLETE EPISODES” section, appends the manually configured `destination_link` twice, and bolds each non-empty line. A custom `notification_template` can use `{caption_prefix}`, `{qualities}`, and `{destination_link}`.

```json
"notification_channel": -1007777777777,
"notification_template": "{caption_prefix}\n\n{qualities}\n\n▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬\n      🍿 COMPLETE EPISODES 🍿\n\n⚜️Join Below Link For Download👇\n{destination_link}\n{destination_link}"
```

Omit `notification_channel` or set it to `null` to disable notifications for that route. A `destination_link` is required whenever notifications are enabled.

Add `destination_link` to set the private/public Telegram link for this route. The configured link is appended once after the quality summary:

```json
"destination_link": "https://t.me/c/5886609039/425"
```

`RENAMERS` is a JSON array with a `bot` and integer `output_ch` for each renamer, for example `RENAMERS=[{"bot":"renamer_one","output_ch":-1001234567890}]`. Before uploading a thumbnail, the bot sends `/clearall` to that renamer and continues when it receives any message from that bot. If it gets no message within 15 seconds, it retries every 60 seconds until one arrives. “Success: User data cleared.” and “Notice: No user data found to clear.” are the expected replies. It then uploads the thumbnail and sends `/thumb` as a reply, using the same confirmation and retry schedule for “Thumbnail saved successfully.” After forwarding files, it waits for the renamer’s “Added … files to queue” message, then waits 10 seconds before sending `/done`. This applies to each configured renamer when selected. On Railway, set the global variables and `CHANNELS_JSON` under the service’s **Variables** page.

At each startup, the bot records the latest message ID in every source channel as a fresh in-memory baseline; posts at or below it are not backfilled. During operation, live updates are handled immediately, and a poll every 60 seconds checks for newer IDs in case a live update was missed. A `(channel_id, message_id)` set prevents a post found by both paths from being queued twice. Both paths keep the existing photo-and-caption requirement. Posts created while the bot is offline before a restart are part of that startup baseline and are intentionally not recovered.

Up to two source posts are processed in parallel. Links within each post are prepared concurrently; whenever a link is ready, it is assigned to the next available renamer instead of waiting for earlier links from the same post to finish. A renamer returns to the shared pool as soon as its renamed files are collected, while link batching and shortening continue separately. Each post is staged immediately; its destination post appears as soon as any link has been processed successfully, with unfinished links marked “⏳ Coming soon...”. The destination caption is edited as further links complete, and each non-empty destination caption line is bold. Source formatting is flattened before staging so source formatting entities are not reused in generated captions. Relative logo and session paths are resolved from the project directory.

For Railway, generate a Telethon StringSession on your own computer. Put `API_ID` and `API_HASH` in a local `.env`, install the requirements, then run:

```sh
python generate_session.py
```

Enter your Telegram phone number, login code, and (if enabled) 2FA password. Copy the generated session string directly into Railway's `TELEGRAM_SESSION_STRING` variable. It grants access to your Telegram account: never share it, put it in source code, or commit it to GitHub.

For VPS/systemd deployments, you can instead log in interactively once with:

```sh
python mainn.py
```

Keep the resulting session file private. If using the file-based session on Railway, attach a persistent volume and set `SESSION_PATH` to a path on that volume.

## Run continuously with systemd

Create `/etc/systemd/system/telegram-worker.service`, replacing `/opt/8888` and `YOUR_LINUX_USER` with the project path and Linux account:

```ini
[Unit]
Description=Telegram processing worker
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=YOUR_LINUX_USER
WorkingDirectory=/opt/8888
EnvironmentFile=/opt/8888/.env
ExecStart=/opt/8888/.venv/bin/python /opt/8888/mainn.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Then enable and start it:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now telegram-worker
sudo systemctl status telegram-worker
sudo journalctl -u telegram-worker -f
```

## Railway

The included `railpack.json` sets the worker start command to `python mainn.py`. In the Railway service's Variables settings, configure the global environment variables, add `TELEGRAM_SESSION_STRING` from the local generation step, and set `RAILPACK_PYTHON_PLAYWRIGHT_INSTALL=1` so Chromium and its system dependencies are installed during the build. Since `channels.json` is private and ignored by Git, set `CHANNELS_JSON` to the JSON array of routes from that file in Railway Variables.

The session-string variable avoids relying on Railway's ephemeral filesystem for Telegram login state.
