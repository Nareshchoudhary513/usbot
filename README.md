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
chmod 600 .env
```

Set `API_ID`, `API_HASH`, `SOURCE_CHANNELS`, `DESTINATION_CHANNEL`, `FILE_GROUP`, `STAGING_CHANNEL`, `LOG_CHANNEL`, `BYPASS_BOT`, `STORAGE_BOT`, and `RENAMERS` in `.env`. `SOURCE_CHANNELS` accepts comma-separated IDs. `RENAMERS` is a JSON array with a `bot` and integer `output_ch` for each renamer. Relative logo and session paths are resolved from the project directory.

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

The included `railpack.json` sets the worker start command to `python mainn.py`. In the Railway service's Variables settings, configure the required environment variables listed above, add `TELEGRAM_SESSION_STRING` from the local generation step, and set `RAILPACK_PYTHON_PLAYWRIGHT_INSTALL=1` so Chromium and its system dependencies are installed during the build. `SOURCE_CHANNELS` should be comma-separated, and `RENAMERS` should be a JSON array.

The session-string variable avoids relying on Railway's ephemeral filesystem for Telegram login state.
