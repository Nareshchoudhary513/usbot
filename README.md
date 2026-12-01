# VPS setup

This script supports Python 3.10+ on Linux. Keep your Telegram API credentials, `.env` file, and Telethon session file private.

## Install

Copy the project files to your VPS, then from the project directory:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
playwright install --with-deps chromium
cp .env.example .env
nano .env
chmod 600 .env
```

Set `API_ID` and `API_HASH` in `.env`, and check the channel IDs, bot usernames, and renamer output IDs. `SOURCE_CHANNELS` accepts comma-separated IDs. `RENAMERS` is a JSON array with a `bot` and integer `output_ch` for each renamer. Relative logo and session paths are resolved from the project directory.

Log in once interactively to create the persistent Telethon session:

```sh
python mainn.py
```

Enter the Telegram phone number, login code, and (if enabled) 2FA password when prompted. Once the bot reports that it started, stop it with Ctrl+C. Do not copy or share the resulting session file; it grants access to the Telegram account.

With the default `SESSION_PATH`, restrict the session file after login:

```sh
chmod 600 session.session
```

If you set a different `SESSION_PATH`, apply the same permission to its generated `.session` file.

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
