import asyncio
import json
import unicodedata
import re
import os
import sys
import uuid
import html
import urllib.parse
import urllib.request
import urllib.error
from pathlib import Path
from types import SimpleNamespace
import numpy as np
from dotenv import load_dotenv
from urllib.parse import urlparse, parse_qs
from telethon import TelegramClient, events, Button
from telethon.errors import FloodWaitError, BotResponseTimeoutError
from telethon.extensions import markdown as tg_markdown
from telethon.sessions import StringSession
from telethon.tl.types import MessageEntityBlockquote, MessageEntityBold
from PIL import Image
from playwright.async_api import async_playwright


# ─────────────────────────────────────────────
#  CONFIG
# ─────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def _env_int(name: str) -> int:
    value = _required_env(name)
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _load_channel_routes(config_path: Path) -> dict[int, dict]:
    configured_json = os.getenv("CHANNELS_JSON", "").strip()
    if configured_json:
        try:
            entries = json.loads(configured_json)
        except json.JSONDecodeError as exc:
            raise ValueError("CHANNELS_JSON must contain valid JSON") from exc
    else:
        try:
            entries = json.loads(config_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ValueError(
                f"Missing channel routing file: {config_path}; "
                "create it or set CHANNELS_JSON"
            ) from exc
        except json.JSONDecodeError as exc:
            raise ValueError(f"{config_path} must contain valid JSON") from exc

    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{config_path} must contain at least one channel route")

    routes = {}
    seen_names: set[str] = set()
    channel_fields = ("source_channel", "destination_channel", "staging_channel")
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"Channel route {index} must be a JSON object")

        route = {}
        for field in channel_fields:
            channel_id = entry.get(field)
            if type(channel_id) is not int:
                raise ValueError(f"Channel route {index} field {field} must be an integer ID")
            route[field] = channel_id

        storage_bot = entry.get("storage_bot")
        if not isinstance(storage_bot, str) or not storage_bot.strip():
            raise ValueError(f"Channel route {index} must have a storage_bot username")
        route["storage_bot"] = storage_bot.strip().lstrip("@")
        if not route["storage_bot"]:
            raise ValueError(f"Channel route {index} storage_bot username cannot be empty")

        notification_channel = entry.get("notification_channel")
        if notification_channel is not None and type(notification_channel) is not int:
            raise ValueError(
                f"Channel route {index} notification_channel must be an integer ID"
            )
        route["notification_channel"] = notification_channel

        notification_template = entry.get("notification_template")
        if notification_template is not None and not isinstance(notification_template, str):
            raise ValueError(
                f"Channel route {index} notification_template must be a string"
            )
        route["notification_template"] = notification_template

        destination_link = entry.get("destination_link")
        if destination_link is not None:
            if not isinstance(destination_link, str) or not destination_link.strip():
                raise ValueError(
                    f"Channel route {index} destination_link must be a non-empty string"
                )
        route["destination_link"] = (
            destination_link.strip() if destination_link is not None else None
        )
        if notification_channel is not None and destination_link is None:
            raise ValueError(
                f"Channel route {index} must set destination_link when "
                "notification_channel is configured"
            )

        after_post = entry.get("after_post", [])
        if not isinstance(after_post, list):
            raise ValueError(f"Channel route {index} after_post must be a list")
        route["after_post"] = []
        for extra_index, extra in enumerate(after_post, start=1):
            if not isinstance(extra, dict):
                raise ValueError(
                    f"Channel route {index} after_post item {extra_index} must be an object"
                )
            from_channel = extra.get("from_channel")
            message_id = extra.get("message_id")
            if type(from_channel) is not int:
                raise ValueError(
                    f"Channel route {index} after_post item {extra_index} "
                    "from_channel must be an integer ID"
                )
            if type(message_id) is not int or message_id <= 0:
                raise ValueError(
                    f"Channel route {index} after_post item {extra_index} "
                    "message_id must be a positive integer"
                )
            route["after_post"].append(
                {"from_channel": from_channel, "message_id": message_id}
            )

        name = entry.get("name")
        if name is not None:
            if not isinstance(name, str) or not name.strip().lstrip("#@"):
                raise ValueError(f"Channel route {index} name must be a non-empty string")
            name = name.strip().lstrip("#@").lower()
            if name in seen_names:
                raise ValueError(f"Duplicate channel route name in route {index}: {name}")
            seen_names.add(name)
        route["name"] = name

        is_test = entry.get("is_test", False)
        if not isinstance(is_test, bool):
            raise ValueError(f"Channel route {index} is_test must be true or false")
        route["is_test"] = is_test

        source = route["source_channel"]
        if source in routes:
            raise ValueError(f"Duplicate source_channel in channel route {index}: {source}")
        routes[source] = route

    return routes


def _load_renamers() -> list[dict]:
    try:
        entries = json.loads(_required_env("RENAMERS"))
    except json.JSONDecodeError as exc:
        raise ValueError("RENAMERS must be a JSON array") from exc

    if not isinstance(entries, list) or not entries:
        raise ValueError("RENAMERS must contain at least one renamer")

    renamers = []
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict) or not isinstance(entry.get("bot"), str):
            raise ValueError(f"RENAMERS entry {index} must have a bot name")
        try:
            output_ch = int(entry["output_ch"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"RENAMERS entry {index} must have an integer output_ch") from exc
        renamers.append({"bot": entry["bot"].strip().lstrip("@"), "output_ch": output_ch})

    if any(not entry["bot"] for entry in renamers):
        raise ValueError("RENAMERS bot names cannot be empty")
    return renamers


def _configured_path(name: str, default: str) -> str:
    path = Path(os.getenv(name, default).strip() or default).expanduser()
    if not path.is_absolute():
        path = BASE_DIR / path
    return str(path)


api_id = _env_int("API_ID")
api_hash = _required_env("API_HASH")
channel_routes = _load_channel_routes(BASE_DIR / "channels.json")
source_channels = list(channel_routes)
route_by_name = {r["name"]: r for r in channel_routes.values() if r.get("name")}

# Test channel: caption mein destination tag likho, jaise
#   #to movies     |     to: movies     |     >> movies
DEST_TAG_PATTERN = re.compile(
    r"^[ \t]*(?:#to\b[ \t]*[:=\-]?|to[ \t]*[:=]|dest(?:ination)?[ \t]*[:=]|>>)[ \t]*(\S+)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


def resolve_route(chat_id: int, text: str):
    """Returns (route, caption_text) or None if the post must be skipped."""
    route = channel_routes.get(chat_id)
    if route is None:
        return None
    if not route.get("is_test"):
        return route, text

    match = DEST_TAG_PATTERN.search(text)
    if not match:
        print("🧪 Test channel post — destination tag nahi mila, test route ka default destination use hoga")
        return route, text

    target_name = match.group(1).strip().lstrip("#@").lower()
    target = route_by_name.get(target_name)
    if target is None or target.get("is_test"):
        print(
            f"🧪 Test channel post skip — unknown destination '{target_name}'. "
            f"Available names: {sorted(route_by_name)}"
        )
        return None

    cleaned = (text[:match.start()] + text[match.end():])
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    print(f"🧪 Test channel post → destination route '{target_name}'")
    return target, cleaned


post_route: dict[tuple[int, int], tuple[dict, str]] = {}
file_group = _env_int("FILE_GROUP")
log_channel = _env_int("LOG_CHANNEL")

bypass_bot = _required_env("BYPASS_BOT").lstrip("@")
storage_bots = [route["storage_bot"] for route in channel_routes.values()]
storage_bot_names = list(dict.fromkeys(storage_bots))
RENAMERS = _load_renamers()

LOGO_WHITE_PATH = _configured_path("LOGO_WHITE_PATH", "logoblack.jpeg")
LOGO_BLACK_PATH = _configured_path("LOGO_BLACK_PATH", "logowhite.jpeg")
SESSION_PATH = _configured_path("SESSION_PATH", "session")
TELEGRAM_SESSION_STRING = os.getenv("TELEGRAM_SESSION_STRING", "").strip()
# ─── ASK BOT (test channel: buttons se destination poochna) ───
ASK_BOT_TOKEN = os.getenv("ASK_BOT_TOKEN", "").strip()
ASK_CHAT      = os.getenv("ASK_CHAT", "").strip()   # optional: question kahan bhejna hai (default: test channel)
ASK_ALLOWED_IDS = {
    int(x) for x in os.getenv("ASK_ALLOWED_IDS", "").replace(" ", "").split(",")
    if x.lstrip("-").isdigit()
}
ASK_TIMEOUT   = 3600   # itni der mein button na dabe to post skip
LOGO_SIZE_RATIO = 0.45
LOGO_PADDING    = 20

# ─── FILE COLLECTION (event-driven) ───────────
FILE_POLL_INTERVAL = 5
FILE_WAIT_TIMEOUT  = 60
RENAMER_TIMEOUT    = 7200
RENAMER_ACK_TIMEOUT = 15
RENAMER_ACK_RETRY_INTERVAL = 60
SOURCE_POLL_INTERVAL = 60
HOW_TO_LINK        = os.getenv("HOW_TO_LINK", "https://t.me/howtoopenlinkslucifer/29").strip()
PENDING_LINK_TEXT  = "⏳ Coming soon..."

# ─── LINE MARKERS TO IGNORE ───────────────────
SKIP_LINE_MARKERS = ["simple video", "sample video", "how to download", "click here"]

# ─── BYPASS RETRY CONFIG ──────────────────────
BYPASS_TIMEOUTS     = [60, 30]   # bot 1: attempt 1 = 60s, attempt 2 = 30s
BYPASS_RETRY_WAIT  = 5
BYPASS_MAX_HOPS    = 3
FALLBACK_BYPASS_BOT = (os.getenv("FALLBACK_BYPASS_BOT", "BlazeBypassBot").strip().lstrip("@") or "BlazeBypassBot")
FALLBACK_BYPASS_TIMEOUTS = [30, 15]   # bot 2: attempt 1 = 30s, attempt 2 = 15s
FALLBACK_BYPASS_INTERVAL = 30

# ─── STORAGE BOT WAIT CONFIG (event-driven) ───
STORAGE_ACK_TIMEOUT  = 20
STORAGE_LINK_TIMEOUT = 45
GENLINK_LINK_TIMEOUT = 150
GENLINK_BUTTON_TEXT  = "GENERATE LINK"
# ─────────────────────────────────────────────

telegram_session = (
    StringSession(TELEGRAM_SESSION_STRING)
    if TELEGRAM_SESSION_STRING
    else SESSION_PATH
)
client           = TelegramClient(telegram_session, api_id, api_hash)
processed        = set()
startup_message_ids: dict[int, int] = {}
last_checked_message_ids: dict[int, int] = {}
source_checkpoints_ready = asyncio.Event()
renamer_events   = [asyncio.Event() for _ in RENAMERS]
renamer_clearall_events = [asyncio.Event() for _ in RENAMERS]
renamer_thumb_events = [asyncio.Event() for _ in RENAMERS]
renamer_queue_events = [asyncio.Event() for _ in RENAMERS]
file_group_lock  = asyncio.Lock()

bypass_bot_lock  = asyncio.Lock()
bypass_pending: dict[tuple[str, str], asyncio.Future] = {}  # (link, bot_lower) -> future

renamer_busy = [False for _ in RENAMERS]
renamer_available = asyncio.Condition()

file_bot_lock    = asyncio.Lock()
storage_bot_locks = {bot.lower(): asyncio.Lock() for bot in set(storage_bots)}
MAX_PARALLEL_POSTS = 6   # posts processed at the same time (renamers still limit the heavy part)
post_semaphore   = asyncio.Semaphore(MAX_PARALLEL_POSTS)

INTER_SEND_DELAY = 5

storage_bot_queues = {bot.lower(): asyncio.Queue() for bot in set(storage_bots)}


async def get_free_renamer_idx() -> int:
    async with renamer_available:
        while True:
            for i, busy in enumerate(renamer_busy):
                if not busy:
                    renamer_busy[i] = True
                    print(f"🟢 Renamer #{i+1} acquired")
                    return i
            await renamer_available.wait()


async def release_renamer(idx: int):
    async with renamer_available:
        renamer_busy[idx] = False
        print(f"🔓 Renamer #{idx+1} released")
        renamer_available.notify(1)


# ══════════════════════════════════════════════
#  FLOOD-SAFE SEND/FORWARD WRAPPERS
# ══════════════════════════════════════════════
async def safe_send_message(entity, text, max_retries: int = 3, **kwargs):
    await asyncio.sleep(INTER_SEND_DELAY)
    for attempt in range(1, max_retries + 1):
        try:
            return await client.send_message(entity, text, **kwargs)
        except FloodWaitError as e:
            wait_s = e.seconds + 2
            print(f"  🚦 FloodWait on send_message (attempt {attempt}/{max_retries}) "
                  f"— Telegram ne {e.seconds}s maanga, {wait_s}s wait kar raha hoon...")
            await asyncio.sleep(wait_s)
    return await client.send_message(entity, text, **kwargs)


async def safe_forward_messages(entity, messages, from_peer, max_retries: int = 3, **kwargs):
    await asyncio.sleep(INTER_SEND_DELAY)
    for attempt in range(1, max_retries + 1):
        try:
            return await client.forward_messages(entity, messages, from_peer, **kwargs)
        except FloodWaitError as e:
            wait_s = e.seconds + 2
            print(f"  🚦 FloodWait on forward_messages (attempt {attempt}/{max_retries}) "
                  f"— Telegram ne {e.seconds}s maanga, {wait_s}s wait kar raha hoon...")
            await asyncio.sleep(wait_s)
    return await client.forward_messages(entity, messages, from_peer, **kwargs)


async def safe_send_file(entity, max_retries: int = 3, **kwargs):
    await asyncio.sleep(INTER_SEND_DELAY)
    for attempt in range(1, max_retries + 1):
        try:
            return await client.send_file(entity, **kwargs)
        except FloodWaitError as e:
            wait_s = e.seconds + 2
            print(f"  🚦 FloodWait on send_file (attempt {attempt}/{max_retries}) "
                  f"— Telegram ne {e.seconds}s maanga, {wait_s}s wait kar raha hoon...")
            await asyncio.sleep(wait_s)
    return await client.send_file(entity, **kwargs)


def _drain_queue(q: asyncio.Queue):
    while not q.empty():
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            break


# ══════════════════════════════════════════════
#  BYPASS WATCHER
# ══════════════════════════════════════════════
_bypass_bot_names = list(dict.fromkeys((bypass_bot, FALLBACK_BYPASS_BOT)))
_bypass_bot_usernames = {bot.lower() for bot in _bypass_bot_names}

# URL characters: stop at whitespace, *, and markdown link closers ] )
_URL_CAPTURE = r'(https?://[^\s\*\n\]\)]+)'


def _plain_text(message) -> str:
    """
    Always prefer raw_text (plain, no markdown) so that hyperlinks such as
    [https://x](https://x) are not turned into markdown syntax.
    """
    return (
        getattr(message, "raw_text", None)
        or getattr(message, "text", None)
        or ""
    )


def _clean_captured_url(url: str) -> str:
    return url.strip().rstrip(").,]")


def _extract_original_link(message_text: str) -> str | None:
    match = re.search(
        r'Original\s*link\s*[:\-]?\s*[\*\s]*' + _URL_CAPTURE,
        message_text,
        re.IGNORECASE,
    )
    if not match:
        return None
    return _clean_captured_url(match.group(1))


def _extract_bypassed_url(message_text: str) -> str | None:
    match = re.search(
        r'Bypass(?:ed)?\s*link\s*(?:is\s*)?[:\-]?\s*[✅⚡️\*\s]*' + _URL_CAPTURE,
        message_text,
        re.IGNORECASE,
    )
    if not match:
        return None

    bypassed_url = _clean_captured_url(match.group(1))
    if bypassed_url.endswith(("?", "&")):
        continuation = re.match(
            r'\s*([A-Za-z0-9_.~%-]+=[^\s\*\n]+)',
            message_text[match.end():],
        )
        if continuation:
            bypassed_url += continuation.group(1)
    return bypassed_url


def _find_bypassed_result(
    messages,
    requested_link: str,
) -> str | None:
    for message in messages:
        message_text = _plain_text(message)
        bypassed_url = _extract_bypassed_url(message_text)
        if not bypassed_url:
            continue

        original_link = _extract_original_link(message_text)
        if original_link == requested_link:
            return bypassed_url
    return None


async def _handle_bypass_message(event):
    msg = _plain_text(event.message)
    bypassed_url = _extract_bypassed_url(msg)
    if not bypassed_url:
        return

    sender = await event.get_sender()
    responding_bot = (getattr(sender, "username", "") or "").lower()
    if responding_bot not in _bypass_bot_usernames:
        chat = await event.get_chat()
        responding_bot = (getattr(chat, "username", "") or "").lower()
        if responding_bot not in _bypass_bot_usernames:
            return

    original_link = _extract_original_link(msg)
    print(f"⚡ bypass_watcher: URL pakda → {bypassed_url} (original: {original_link})")

    pending_for_bot = [
        (key, fut)
        for key, fut in list(bypass_pending.items())
        if key[1] == responding_bot and not fut.done()
    ]

    # 1) Exact match on the Original Link shown in the bot's reply
    matched = [
        (key, fut) for key, fut in pending_for_bot
        if original_link and key[0] == original_link
    ]

    # 2) If the bot normalised the link and nothing matched, but only one
    #    request is waiting on this bot, it must be the one.
    if not matched and len(pending_for_bot) == 1:
        matched = pending_for_bot

    for key, fut in matched:
        if not fut.done():
            fut.set_result(bypassed_url)
            print(f"  ✅ Future resolved for: @{key[1]} | {key[0][:60]}")


@client.on(events.NewMessage(incoming=True))
async def bypass_watcher(event):
    await _handle_bypass_message(event)


@client.on(events.MessageEdited(incoming=True))
async def bypass_edit_watcher(event):
    await _handle_bypass_message(event)


# ══════════════════════════════════════════════
#  STORAGE BOT WATCHER
# ══════════════════════════════════════════════
@client.on(events.NewMessage(chats=storage_bot_names, incoming=True))
async def storage_bot_watcher(event):
    chat = await event.get_chat()
    bot = (getattr(chat, "username", "") or "").lower()
    queue = storage_bot_queues.get(bot)
    if queue is not None:
        await queue.put(event.message)


@client.on(events.MessageEdited(chats=storage_bot_names, incoming=True))
async def storage_bot_edit_watcher(event):
    chat = await event.get_chat()
    bot = (getattr(chat, "username", "") or "").lower()
    queue = storage_bot_queues.get(bot)
    if queue is not None:
        await queue.put(event.message)


async def wait_for_storage_message(storage_bot: str, timeout: float = STORAGE_ACK_TIMEOUT):
    try:
        queue = storage_bot_queues[storage_bot.lower()]
        return await asyncio.wait_for(queue.get(), timeout=timeout)
    except asyncio.TimeoutError:
        return None


async def wait_for_storage_link(
    storage_bot: str, timeout: float = STORAGE_LINK_TIMEOUT, label: str = ""
) -> str | None:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return None
        msg = await wait_for_storage_message(storage_bot, timeout=remaining)
        if msg is None:
            return None
        preview = (msg.text or "").strip().replace("\n", " ")[:80]
        if not preview and msg.media:
            preview = f"<media: {type(msg.media).__name__}>"
        print(f"    👀 {label}storage_bot msg: {preview!r}")
        if msg.text:
            match = re.search(r'https?://[^\s]+', msg.text)
            if match:
                url = match.group(0).rstrip(').,~]>"\'')
                return url


_SMALLCAPS = {
    'ɪ': 'i', 'ı': 'i', 'ᴀ': 'a', 'ʙ': 'b', 'ᴄ': 'c', 'ᴅ': 'd', 'ᴇ': 'e',
    'ꜰ': 'f', 'ɢ': 'g', 'ʜ': 'h', 'ᴊ': 'j', 'ᴋ': 'k', 'ʟ': 'l', 'ᴍ': 'm',
    'ɴ': 'n', 'ᴏ': 'o', 'ᴘ': 'p', 'ǫ': 'q', 'ʀ': 'r', 'ꜱ': 's', 'ᴛ': 't',
    'ᴜ': 'u', 'ᴠ': 'v', 'ᴡ': 'w', 'ʏ': 'y', 'ᴢ': 'z',
}


def _norm_btn_text(t: str) -> str:
    t = unicodedata.normalize("NFKD", t or "").lower()
    t = "".join(_SMALLCAPS.get(c, c) for c in t)
    return "".join(c for c in t if c.isascii() and c.isalpha())


async def click_storage_button(storage_bot: str, button_text: str, timeout: float = 30, label: str = "",
                               fallback_first: bool = False) -> bool:
    target = _norm_btn_text(button_text)
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        msg = await wait_for_storage_message(storage_bot, timeout=remaining)
        if msg is None:
            return False

        preview = (msg.text or "").strip().replace("\n", " ")[:80]
        print(f"    👀 {label}storage_bot msg: {preview!r} | buttons: {bool(msg.buttons)}")

        if not msg.buttons:
            continue

        all_btns = [btn for row in msg.buttons for btn in row]
        print(f"    🔘 {label}buttons seen: {[b.text for b in all_btns]!r}")

        chosen = next((b for b in all_btns if target in _norm_btn_text(b.text)), None)
        if chosen is None and fallback_first:
            chosen = all_btns[0]
            print(f"    ⚠️ Text match nahi hua — pehla button try kar raha hoon: {chosen.text!r}")
        if chosen is None:
            continue

        try:
            await asyncio.sleep(1)
            await chosen.click()
            print(f"    ✅ Button clicked: {chosen.text!r}")
            return True
        except BotResponseTimeoutError:
            print(f"    ✅ Button clicked (bot ne callback answer nahi diya): {chosen.text!r}")
            return True
        except Exception as e:
            print(f"    ❌ Button click error: {e}")
            return False


# ══════════════════════════════════════════════
#  RENAMER WATCHER
# ══════════════════════════════════════════════
async def _handle_renamer_event(event):
    chat     = await event.get_chat()
    username = getattr(chat, "username", "") or ""
    idx = next((i for i, r in enumerate(RENAMERS) if r["bot"].lower() == username.lower()), None)
    if idx is None:
        return

    text = event.message.text or ""
    renamer_clearall_events[idx].set()
    if re.search(
        r"\bsuccess:\s*user\s+data\s+cleared\."
        r"|\bnotice:\s*no\s+user\s+data\s+found\s+to\s+clear\.",
        text,
        re.IGNORECASE,
    ):
        print(f"✅ Renamer #{idx+1} confirmed /clearall")
    if re.search(r"thumbnail\s+saved\s+successfully", text, re.IGNORECASE):
        print(f"✅ Renamer #{idx+1} thumbnail saved")
        renamer_thumb_events[idx].set()
    if re.search(r"\badded\s+\d+\s+files?\s+to\s+queue\b", text, re.IGNORECASE):
        print(f"✅ Renamer #{idx+1} confirmed files added to queue")
        renamer_queue_events[idx].set()
    if re.search(r'task\s*\d*\s*completed', text, re.IGNORECASE):
        print(f"✅ Renamer #{idx+1} Task Completed!")
        renamer_events[idx].set()


@client.on(events.NewMessage(chats=[r["bot"] for r in RENAMERS], incoming=True))
async def renamer_watcher(event):
    await _handle_renamer_event(event)


@client.on(events.MessageEdited(chats=[r["bot"] for r in RENAMERS], incoming=True))
async def renamer_edit_watcher(event):
    await _handle_renamer_event(event)


# ══════════════════════════════════════════════
#  EXTRACT LINKS
# ══════════════════════════════════════════════
def _is_skip_line(line: str) -> bool:
    low = line.lower()
    return any(marker in low for marker in SKIP_LINE_MARKERS)


def _is_sample_video_link_line(lines: list[str], index: int) -> bool:
    line = lines[index]
    if "sample video" in line.lower():
        return True
    if not re.search(r"https?://", line):
        return False
    for previous in range(index - 1, -1, -1):
        if not lines[previous].strip():
            continue
        return "sample video" in lines[previous].lower()
    return False


def _is_simple_video_link_line(lines: list[str], index: int) -> bool:
    line = lines[index]
    if "simple video" in line.lower():
        return True
    if not re.search(r"https?://", line):
        return False
    for previous in range(index - 1, -1, -1):
        if not lines[previous].strip():
            continue
        return "simple video" in lines[previous].lower()
    return False


def _clean_url(url: str) -> str:
    out = []
    for ch in url:
        if ord(ch) > 0x2000:
            break
        out.append(ch)
    return ''.join(out).rstrip(').,~*\'"')


def extract_links(text: str) -> list[tuple[str, str]]:
    lines = text.splitlines()
    results: list[tuple[str, str]] = []
    seen: set[str] = set()

    for i, line in enumerate(lines):
        if _is_skip_line(line) or _is_sample_video_link_line(lines, i):
            continue

        urls = re.findall(r'https?://[^\s\)\]]+', line)
        if not urls:
            continue

        label = None
        for j in range(i - 1, max(i - 4, -1), -1):
            cand = lines[j].strip()
            if not cand:
                continue
            if _is_skip_line(cand):
                break
            cand = re.sub(r'https?://\S+', '', cand)
            cand = re.sub(r'[\[\]\(\)🔰👇*]', '', cand).strip(' :')
            label = cand if cand else None
            break

        for raw_url in urls:
            url = _clean_url(raw_url)
            if not url or url in seen:
                continue

            link_label = label or f"link_{len(results) + 1}"
            if label and len(urls) > 1:
                link_label = f"{label} {len(results) + 1}"
            seen.add(url)
            results.append((link_label, url))

    print(f"✅ Extracted links: {results}")
    return results


# ══════════════════════════════════════════════
#  CAPTION EDIT
# ══════════════════════════════════════════════
def edit_caption(text: str) -> str:
    lines = text.splitlines()

    protected_indices = set()
    for i, line in enumerate(lines):
        if _is_skip_line(line) or _is_sample_video_link_line(lines, i):
            continue
        if re.search(r'https?://[^\s]+', line):
            protected_indices.add(i)
            for j in range(i - 1, max(i - 4, -1), -1):
                if not lines[j].strip():
                    continue
                if not _is_skip_line(lines[j]):
                    protected_indices.add(j)
                break

    cleaned = []
    for i, line in enumerate(lines):
        stripped = line.strip()

        if _is_skip_line(stripped) or _is_sample_video_link_line(lines, i):
            continue

        if i not in protected_indices and re.search(r'https?://[^\s]+', stripped):
            continue

        cleaned.append(line)

    while cleaned and not cleaned[-1].strip():
        cleaned.pop()

    first_line_idx = next((i for i, line in enumerate(cleaned) if line.strip()), None)
    if first_line_idx is not None:
        first_line = cleaned[first_line_idx].strip()
        cleaned[first_line_idx] = f'**{first_line}**'
        cleaned.insert(first_line_idx + 1, '')

    cleaned.append('')
    cleaned.append(f'🔗 **HOW TO DOWNLOAD BY LINK:** [CLICK HERE]({HOW_TO_LINK})')

    result = '\n'.join(cleaned)
    print(f"✅ Caption edited:\n{result}\n")
    return result


# ══════════════════════════════════════════════
#  BYPASS LINK
# ══════════════════════════════════════════════
def _is_bypass_intermediate(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.hostname and parsed.hostname.lower() in {"t.me", "telegram.me"}:
        return False
    return bool(parse_qs(parsed.query).get("url"))


async def bypass_link(link: str) -> str | None:
    async def request_from_bot(
        bot: str,
        current_link: str,
        timeouts: list[int],
        retry_interval: int | None = None,
    ) -> str | None:
        key = (current_link, bot.lower())
        retries = len(timeouts)
        for attempt, timeout in enumerate(timeouts, start=1):
            print(f"🔄 @{bot} attempt #{attempt}/{retries}: {current_link}")

            loop = asyncio.get_event_loop()
            fut = loop.create_future()
            bypass_pending[key] = fut
            attempt_started = loop.time()

            try:
                await safe_send_message(bot, current_link)
                print(f"  📨 Link bheja — @{bot} ka wait (max {timeout}s)...")
                deadline = loop.time() + timeout
                while True:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    try:
                        return await asyncio.wait_for(
                            asyncio.shield(fut),
                            timeout=min(5, remaining),
                        )
                    except asyncio.TimeoutError:
                        # Silent history check (safety net for missed edit events)
                        messages = await client.get_messages(bot, limit=10)
                        bypassed_url = _find_bypassed_result(messages, current_link)
                        if bypassed_url:
                            print(f"  ✅ Edited bot reply found in @{bot} history")
                            return bypassed_url
            except asyncio.TimeoutError:
                print(f"  ⏰ @{bot} attempt #{attempt} timeout ({timeout}s)")
            except Exception as e:
                print(f"  ❌ @{bot} attempt #{attempt} error: {e}")
            finally:
                if bypass_pending.get(key) is fut:
                    bypass_pending.pop(key)

            if attempt < retries:
                if retry_interval is None:
                    delay = BYPASS_RETRY_WAIT
                else:
                    elapsed = loop.time() - attempt_started
                    delay = max(0, retry_interval - elapsed)
                if delay:
                    print(f"  🔁 @{bot} ko {delay:.1f}s baad retry karunga...")
                    await asyncio.sleep(delay)
        return None

    async def try_bots(current_link: str) -> str | None:
        """Bot 1 first (all retries); only if all fail, Bot 2 (all retries)."""
        url = await request_from_bot(
            bypass_bot,
            current_link,
            BYPASS_TIMEOUTS,
        )
        if url:
            return url

        if FALLBACK_BYPASS_BOT.lower() == bypass_bot.lower():
            return None

        print(f"  ❌ @{bypass_bot} ke saare attempts khatam; @{FALLBACK_BYPASS_BOT} try karunga")
        return await request_from_bot(
            FALLBACK_BYPASS_BOT,
            current_link,
            FALLBACK_BYPASS_TIMEOUTS,
            retry_interval=FALLBACK_BYPASS_INTERVAL,
        )

    current_link = link
    for hop in range(1, BYPASS_MAX_HOPS + 1):
        print(f"🔄 Bypass hop #{hop}/{BYPASS_MAX_HOPS}")
        url = await try_bots(current_link)

        if url is None:
            print(f"  ❌ Dono bypass bots fail hue: {current_link}")
            return None

        if not _is_bypass_intermediate(url):
            print(f"✅ Final bypassed URL (hop #{hop}): {url}")
            return url

        print(f"  🔁 Intermediate URL mila; bypass bots ko dobara bhej raha hoon: {url}")
        current_link = url

    print(f"  ❌ Bypass hop limit ({BYPASS_MAX_HOPS}) reached: {current_link}")
    return None


# ══════════════════════════════════════════════
#  TG DEEP LINK
# ══════════════════════════════════════════════
async def _get_tg_deep_link_browser(url: str) -> str | None:
    if "telegram.me" in url or "t.me" in url:
        parsed = urlparse(url)
        path   = parsed.path.strip("/")
        params = parse_qs(parsed.query)
        start  = params.get("start", [None])[0]
        if path and start:
            tg_url = f"tg://resolve?domain={path}&start={start}"
            print(f"Direct tg URL: {tg_url}")
            return tg_url

    tg_link = None
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"
        )
        page = await context.new_page()

        async def on_request(request):
            nonlocal tg_link
            if request.url.startswith("tg://"):
                tg_link = request.url

        page.on("request", on_request)
        try:
            await page.goto(url, timeout=25000, wait_until="domcontentloaded")
            await asyncio.sleep(4)
        except Exception as e:
            print(f"Navigation ended: {e}")
        await browser.close()

    return tg_link


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _http_fetch_sync(url: str) -> tuple[str, str]:
    """Fetch url WITHOUT following redirects. Returns (Location header, body)."""
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"
        },
    )
    try:
        with opener.open(request, timeout=15) as response:
            location = response.headers.get("Location", "") or ""
            body = response.read(500_000).decode("utf-8", "replace")
            return location, body
    except urllib.error.HTTPError as exc:
        location = exc.headers.get("Location", "") or ""
        try:
            body = exc.read(500_000).decode("utf-8", "replace")
        except Exception:
            body = ""
        return location, body


def _find_tg_link_in_text(text: str) -> str | None:
    if not text:
        return None
    for candidate in (text, urllib.parse.unquote(text)):
        candidate = html.unescape(candidate)
        m = re.search(r'tg://resolve\?[^\s"\'<>\\]*start=[^\s"\'<>\\]+', candidate)
        if m:
            return m.group(0)
        m = re.search(
            r'https?://(?:t|telegram)\.me/([A-Za-z0-9_]+)\?start=([^\s"\'<>&\\]+)',
            candidate,
        )
        if m:
            return f"tg://resolve?domain={m.group(1)}&start={m.group(2)}"
    return None


async def _get_tg_deep_link_http(url: str, max_hops: int = 3) -> str | None:
    """Light-weight lookup: follow redirects manually and scan headers/HTML."""
    current = url
    for _ in range(max_hops):
        try:
            location, body = await asyncio.to_thread(_http_fetch_sync, current)
        except Exception as exc:
            print(f"  ⚠️ HTTP deep-link fetch failed: {exc}")
            return None

        tg_link = _find_tg_link_in_text(location) or _find_tg_link_in_text(body)
        if tg_link:
            return tg_link

        if location.startswith(("http://", "https://")) and location != current:
            current = location
            continue
        return None
    return None


async def get_tg_deep_link(url: str) -> str | None:
    # 1) Direct t.me link with ?start= — no network needed
    if "telegram.me" in url or "t.me" in url:
        parsed = urlparse(url)
        path   = parsed.path.strip("/")
        start  = parse_qs(parsed.query).get("start", [None])[0]
        if path and start:
            tg_url = f"tg://resolve?domain={path}&start={start}"
            print(f"Direct tg URL: {tg_url}")
            return tg_url

    # 2) Fast HTTP request (no browser)
    tg_link = await _get_tg_deep_link_http(url)
    if tg_link:
        print(f"✅ tg link HTTP se mila: {tg_link}")
        return tg_link

    # 3) Fallback: headless browser
    print("🌐 HTTP se tg link nahi mila — browser fallback...")
    return await _get_tg_deep_link_browser(url)


# ══════════════════════════════════════════════
#  FILE BOT SE FILES COLLECT (event-driven)
#  + LOG CHANNEL ME COPY
#
#  Files aate hi pehle log channel me forward hoti hain.
#  Return value: (log_channel ke messages, log_channel)
#  isliye renamer ko forward log channel se hota hai
#  aur file bot ka delete-timer koi issue nahi karta.
# ══════════════════════════════════════════════
async def collect_files_from_bot(tg_url: str) -> tuple[list, object] | tuple[None, None]:
    parsed       = urlparse(tg_url)
    params       = parse_qs(parsed.query)
    bot_username = params.get("domain", [None])[0]
    start_param  = params.get("start",  [None])[0]

    print(f"File Bot: @{bot_username} | Start: {start_param}")

    if not bot_username:
        print("bot username nahi mila")
        return None, None

    collected_files: list = []
    got_message = asyncio.Event()

    async def on_bot_message(event):
        if event.message.media:
            collected_files.append(event.message)
        got_message.set()

    client.add_event_handler(on_bot_message, events.NewMessage(chats=bot_username, incoming=True))

    try:
        cmd = f"/start {start_param}" if start_param else "/start"
        await safe_send_message(bot_username, cmd)
        print("✅ /start bheja — event-driven wait shuru...")

        elapsed = 0
        while elapsed < FILE_WAIT_TIMEOUT:
            got_message.clear()
            try:
                await asyncio.wait_for(got_message.wait(), timeout=FILE_POLL_INTERVAL)
                print(f"  📨 Naya message mila — {len(collected_files)} files ab tak")
                elapsed = 0
            except asyncio.TimeoutError:
                elapsed += FILE_POLL_INTERVAL
                if collected_files:
                    print(f"✅ {FILE_POLL_INTERVAL}s tak koi naya msg nahi — "
                          f"{len(collected_files)} files stable maan raha hoon")
                    break
    except Exception as e:
        print(f"❌ collect_files_from_bot error for @{bot_username}: {e}")
        return None, None
    finally:
        client.remove_event_handler(on_bot_message, events.NewMessage(chats=bot_username, incoming=True))

    if not collected_files:
        print("❌ Koi file nahi mila")
        return None, None

    print(f"✅ Total {len(collected_files)} files pakdi")

    # ── File bot ka timer delete kare us se pehle: log channel me copy ──
    log_msgs = []
    try:
        sent = await safe_forward_messages(
            log_channel,
            collected_files,
            bot_username,
            drop_author=True,
        )
        if not isinstance(sent, list):
            sent = [sent]
        log_msgs = [m for m in sent if m]
        print(f"📦 {len(log_msgs)} files log channel me forward ho gayi")
    except Exception as e:
        # protected content etc. — media re-send try karo
        print(f"⚠️ Log forward fail ({e}) — send_file se try kar raha hoon")
        try:
            for m in collected_files:
                s = await safe_send_file(log_channel, file=m.media, caption=m.text or "")
                log_msgs.append(s)
            print(f"📦 {len(log_msgs)} files log channel me send ho gayi")
        except Exception as e2:
            print(f"❌ Log channel me daalna fail: {e2}")

    if log_msgs:
        log_msgs.sort(key=lambda m: m.id)
        return log_msgs, log_channel

    # last resort: log fail hua to purane tareeke se chalne do
    return collected_files, bot_username


# ══════════════════════════════════════════════
#  RENAMER KO BHEJO + WAIT + COLLECT
#  (bot_username param ab log_channel bhi ho sakta hai)
# ══════════════════════════════════════════════
async def _send_renamer_clearall_until_ack(renamer_idx: int, r_bot: str):
    clearall_ev = renamer_clearall_events[renamer_idx]
    while True:
        clearall_ev.clear()
        await safe_send_message(r_bot, "/clearall")
        try:
            await asyncio.wait_for(clearall_ev.wait(), timeout=RENAMER_ACK_TIMEOUT)
            print(f"✅ Renamer #{renamer_idx+1} confirmed /clearall")
            return
        except asyncio.TimeoutError:
            print(
                f"⚠️ Renamer #{renamer_idx+1} did not confirm /clearall within "
                f"{RENAMER_ACK_TIMEOUT}s; retrying in "
                f"{RENAMER_ACK_RETRY_INTERVAL}s"
            )

        try:
            await asyncio.wait_for(
                clearall_ev.wait(), timeout=RENAMER_ACK_RETRY_INTERVAL
            )
            print(f"✅ Renamer #{renamer_idx+1} confirmed /clearall")
            return
        except asyncio.TimeoutError:
            continue


async def _send_renamer_thumb_until_ack(renamer_idx: int, r_bot: str, image_id: int):
    thumb_ev = renamer_thumb_events[renamer_idx]
    thumb_ev.clear()
    while True:
        await safe_send_message(r_bot, "/thumb", reply_to=image_id)
        try:
            await asyncio.wait_for(
                thumb_ev.wait(), timeout=RENAMER_ACK_TIMEOUT
            )
            print(f"✅ Renamer #{renamer_idx+1} confirmed thumbnail saved")
            return
        except asyncio.TimeoutError:
            print(
                f"⚠️ Renamer #{renamer_idx+1} did not confirm /thumb within "
                f"{RENAMER_ACK_TIMEOUT}s; retrying in "
                f"{RENAMER_ACK_RETRY_INTERVAL}s"
            )

        try:
            await asyncio.wait_for(
                thumb_ev.wait(), timeout=RENAMER_ACK_RETRY_INTERVAL
            )
            print(f"✅ Renamer #{renamer_idx+1} confirmed thumbnail saved")
            return
        except asyncio.TimeoutError:
            continue


async def send_to_renamer_and_collect(
    collected_files: list,
    bot_username,
    thumb_path: str,
    renamer_idx: int,
) -> list:
    r_bot = RENAMERS[renamer_idx]["bot"]
    r_out = RENAMERS[renamer_idx]["output_ch"]
    r_ev  = renamer_events[renamer_idx]

    print(f"\n📤 Renamer #{renamer_idx+1} (@{r_bot}) ko bhej raha hoon...")

    out_msgs    = await client.get_messages(r_out, limit=1)
    out_last_id = out_msgs[0].id if out_msgs else 0

    await _send_renamer_clearall_until_ack(renamer_idx, r_bot)

    sent_img = await safe_send_file(r_bot, file=thumb_path)
    await asyncio.sleep(2)

    await _send_renamer_thumb_until_ack(renamer_idx, r_bot, sent_img.id)

    print(f"  {len(collected_files)} files forward kar raha hoon...")
    queue_ev = renamer_queue_events[renamer_idx]
    queue_ev.clear()
    await safe_forward_messages(
        r_bot,
        collected_files,
        bot_username,
        drop_author=True,
    )
    print(f"⏳ Renamer #{renamer_idx+1} queue confirmation ka wait...")
    await queue_ev.wait()
    print(f"✅ Renamer #{renamer_idx+1} confirmed files in queue; waiting 10s")
    await asyncio.sleep(10)

    await safe_send_message(r_bot, "/done")
    await asyncio.sleep(15)

    bot_msgs       = await client.get_messages(r_bot, limit=5)
    button_clicked = False
    for bm in bot_msgs:
        if bm.buttons:
            last_btn = bm.buttons[-1][-1]
            print(f"  Button click: '{last_btn.text}'")
            await last_btn.click()
            print(f"  ✅ Button clicked!")
            button_clicked = True
            break
    if not button_clicked:
        print(f"  ❌ Button nahi mila")

    print(f"⏳ Renamer #{renamer_idx+1} Task Completed ka wait...")
    r_ev.clear()
    try:
        await asyncio.wait_for(r_ev.wait(), timeout=RENAMER_TIMEOUT)
        print(f"✅ Renamer #{renamer_idx+1} done!")
    except asyncio.TimeoutError:
        print(f"⚠️ Renamer #{renamer_idx+1} timeout")

    await asyncio.sleep(3)

    out_new_msgs  = await client.get_messages(r_out, limit=50)
    renamed_files = []
    for m in out_new_msgs:
        if m.id <= out_last_id:
            break
        if m.media:
            renamed_files.append(m)
            print(f"  Renamed file: {m.id}")

    print(f"Total {len(renamed_files)} renamed files (Renamer #{renamer_idx+1})")

    if not renamed_files:
        print(f"❌ Renamer #{renamer_idx+1} — koi file nahi mili")
        return []

    async with file_group_lock:
        grp_msgs    = await client.get_messages(file_group, limit=1)
        grp_last_id = grp_msgs[0].id if grp_msgs else 0

        await safe_forward_messages(
            file_group,
            renamed_files,
            r_out,
            drop_author=True,
        )
        print(f"✅ Files group mein forward ho gayi! (Renamer #{renamer_idx+1})")
        await asyncio.sleep(2)

        forwarded  = await client.get_messages(file_group, limit=len(renamed_files) + 5)
        group_msgs = [m for m in forwarded if m.id > grp_last_id and m.media]

    print(f"Group mein {len(group_msgs)} messages (Renamer #{renamer_idx+1})")
    return group_msgs


# ══════════════════════════════════════════════
#  BATCH + SHORTEN
# ══════════════════════════════════════════════
async def batch_shorten_and_update(
    group_msgs:   list,
    storage_bot:  str,
) -> str | None:

    async with storage_bot_locks[storage_bot.lower()]:
        print(f"🔒 storage lock acquired for @{storage_bot} — batch+shorten shuru")

        queue = storage_bot_queues[storage_bot.lower()]
        _drain_queue(queue)
        raw_id = str(file_group).replace("-100", "")

        if len(group_msgs) == 1:
            print(f"📄 Single file — /genlink + forward")
            await safe_send_message(storage_bot, "/genlink")

            ack = await wait_for_storage_message(storage_bot, timeout=STORAGE_ACK_TIMEOUT)
            if ack is None:
                print("❌ /genlink ka ack nahi aaya — lock release")
                return None

            await safe_forward_messages(
                storage_bot,
                group_msgs[0],
                file_group,
                drop_author=True,
            )

            print(f"🔘 {GENLINK_BUTTON_TEXT} button ka wait...")
            clicked = await click_storage_button(
                storage_bot,
                GENLINK_BUTTON_TEXT,
                timeout=GENLINK_LINK_TIMEOUT,
                label="genlink ",
                fallback_first=True,
            )
            if not clicked:
                print(f"❌ {GENLINK_BUTTON_TEXT} button nahi mila/click nahi hua — lock release")
                return None
        else:
            first_id   = group_msgs[-1].id
            last_id    = group_msgs[0].id
            first_link = f"https://t.me/c/{raw_id}/{first_id}"
            last_link  = f"https://t.me/c/{raw_id}/{last_id}"
            print(f"📦 Multi file — /batch {first_id} → {last_id}")

            await safe_send_message(storage_bot, "/batch")
            ack1 = await wait_for_storage_message(storage_bot, timeout=STORAGE_ACK_TIMEOUT)
            if ack1 is None:
                print("❌ /batch ka ack nahi aaya — lock release")
                return None

            await safe_send_message(storage_bot, first_link)
            ack2 = await wait_for_storage_message(storage_bot, timeout=STORAGE_ACK_TIMEOUT)
            if ack2 is None:
                print("❌ first_link ka ack nahi aaya — lock release")
                return None

            await safe_send_message(storage_bot, last_link)

        print("⏳ Batch link ka event-driven wait...")
        if len(group_msgs) == 1:
            batch_link = await wait_for_storage_link(
                storage_bot, timeout=GENLINK_LINK_TIMEOUT, label="genlink "
            )
        else:
            batch_link = await wait_for_storage_link(
                storage_bot, timeout=STORAGE_LINK_TIMEOUT, label="batch "
            )
        if not batch_link:
            print("❌ Batch link nahi mila — lock release")
            return None
        print(f"✅ Batch link: {batch_link}")

        _drain_queue(queue)
        await safe_send_message(storage_bot, "/shortner")
        ack3 = await wait_for_storage_message(storage_bot, timeout=STORAGE_ACK_TIMEOUT)
        if ack3 is None:
            print("❌ /shortner ka ack nahi aaya — lock release")
            return None

        await safe_send_message(storage_bot, batch_link)

        print("⏳ Short link ka event-driven wait...")
        short_link = await wait_for_storage_link(
            storage_bot, timeout=STORAGE_LINK_TIMEOUT, label="shortner "
        )
        if not short_link:
            print("❌ Short link nahi mila — lock release")
            return None
        print(f"✅ Short link: {short_link}")
        return short_link


# ══════════════════════════════════════════════
#  CAPTION -> (text, entities) WITH BLOCKQUOTE
# ══════════════════════════════════════════════
def build_caption(
    caption_md: str,
    *,
    bold_lines: bool = False,
    quote_quality_lines: bool = False,
):
    text, entities = tg_markdown.parse(caption_md)
    entities = list(entities)
    if bold_lines:
        entities = [
            entity for entity in entities if not isinstance(entity, MessageEntityBold)
        ]
        offset = 0
        for line in text.splitlines(keepends=True):
            line_text = line.rstrip("\r\n")
            length = len(line_text.encode("utf-16-le")) // 2
            if line_text.strip():
                entities.append(MessageEntityBold(offset=offset, length=length))
            offset += len(line.encode("utf-16-le")) // 2

    offset = 0
    first_nonempty_line = True
    quote_quality_pattern = re.compile(
        r"\b10[\s-]*bit\b|\bcombined\b", re.IGNORECASE
    )
    for line in text.splitlines(keepends=True):
        line_text = line.rstrip("\r\n").rstrip()
        if line_text.strip():
            is_quality_item = "🔰" in line_text
            is_first_quote = first_nonempty_line
            is_special_quality_quote = (
                quote_quality_lines
                and not is_quality_item
                and quote_quality_pattern.search(line_text)
            )
            if is_first_quote or is_special_quality_quote:
                length = len(line_text.encode("utf-16-le")) // 2
                entities.append(MessageEntityBlockquote(offset=offset, length=length))
            first_nonempty_line = False
        offset += len(line.encode("utf-16-le")) // 2
    return text, entities


# ══════════════════════════════════════════════
#  ASK BOT — test channel post par buttons se destination poochho
# ══════════════════════════════════════════════
bot_client = None                 # helper bot (sirf buttons ke liye)
ask_allowed_ids: set[int] = set()
ask_pending: dict[str, tuple[asyncio.Future, list[str]]] = {}


async def ask_destination(chat_id: int, msg) -> str | None:
    """Buttons bhejo, click ka wait karo. Returns route name, ya None (skip/timeout/error)."""
    names = sorted(route_by_name)
    if not names:
        print("🧪 Koi named route nahi hai — ask nahi kar sakta")
        return None

    token = uuid.uuid4().hex[:8]
    fut = asyncio.get_event_loop().create_future()
    ask_pending[token] = (fut, names)

    rows, row = [], []
    for i, name in enumerate(names):
        row.append(Button.inline(name, f"d:{token}:{i}".encode()))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([Button.inline("❌ Skip", f"d:{token}:x".encode())])

    first_line = next((l.strip() for l in (msg.raw_text or "").splitlines() if l.strip()), "")[:80]
    question_text = f"📤 Ye post kis channel mein daalni hai?\n\n{first_line}"
    target = int(ASK_CHAT) if ASK_CHAT else chat_id

    try:
        question = await bot_client.send_message(
            target,
            question_text,
            buttons=rows,
            reply_to=msg.id if target == chat_id else None,
        )
    except Exception as exc:
        ask_pending.pop(token, None)
        print(f"❌ Ask bot question nahi bhej paya ({exc}) — post skip. "
              "Bot ko test channel mein admin banao (ya ASK_CHAT check karo).")
        return None

    choice = None
    try:
        choice = await asyncio.wait_for(fut, timeout=ASK_TIMEOUT)
    except asyncio.TimeoutError:
        print(f"⏰ Destination choose nahi hua ({ASK_TIMEOUT}s) — post skip | id={msg.id}")
    finally:
        ask_pending.pop(token, None)

    result_text = (
        f"✅ Post → {choice}\n\n{first_line}" if choice
        else f"⏭ Skip kar di gayi\n\n{first_line}"
    )
    try:
        await bot_client.edit_message(question, result_text)
    except Exception:
        pass
    return choice


async def on_ask_callback(event):
    data = (event.data or b"").decode(errors="ignore")
    match = re.fullmatch(r"d:([0-9a-f]{8}):(\d+|x)", data)
    if not match:
        return
    if event.sender_id not in ask_allowed_ids:
        await event.answer("Tumhe allowed nahi hai", alert=True)
        return

    token, idx = match.groups()
    entry = ask_pending.get(token)
    if entry is None:
        await event.answer("Ye sawaal expire ho gaya", alert=True)
        return
    fut, names = entry
    if fut.done():
        await event.answer("Pehle hi choose ho chuka hai")
        return

    if idx == "x":
        fut.set_result(None)
        await event.answer("Skip")
        return
    name = names[int(idx)]
    fut.set_result(name)
    await event.answer(f"✅ {name}")


ask_number_pending: dict[int, list[dict]] = {}   # chat_id -> pending number questions


async def ask_destination_by_number(chat_id: int, msg) -> str | None:
    """Numbered list reply karo; user number likhe to wo channel chuno."""
    names = sorted(route_by_name)
    if not names:
        print("🧪 Koi named route nahi hai — ask nahi kar sakta")
        return None

    first_line = next((l.strip() for l in (msg.raw_text or "").splitlines() if l.strip()), "")[:80]
    listing = "\n".join(f"{i}. {name}" for i, name in enumerate(names, start=1))
    question_text = (
        "📤 Ye post kis channel mein daalni hai?\n\n"
        f"{listing}\n0. Skip\n\n"
        "Number bhejo (is message par reply karo ya seedha number likho)."
    )
    try:
        question = await safe_send_message(chat_id, question_text, reply_to=msg.id)
    except Exception as exc:
        print(f"❌ Question bhej nahi paya ({exc}) — post skip")
        return None

    entry = {
        "future": asyncio.get_event_loop().create_future(),
        "names": names,
        "question_id": question.id,
    }
    ask_number_pending.setdefault(chat_id, []).append(entry)

    choice = None
    try:
        choice = await asyncio.wait_for(entry["future"], timeout=ASK_TIMEOUT)
    except asyncio.TimeoutError:
        print(f"⏰ Destination choose nahi hua ({ASK_TIMEOUT}s) — post skip | id={msg.id}")
    finally:
        try:
            ask_number_pending.get(chat_id, []).remove(entry)
        except ValueError:
            pass

    result_text = (
        f"✅ Post → {choice}\n\n{first_line}" if choice
        else f"⏭ Skip kar di gayi\n\n{first_line}"
    )
    try:
        await client.edit_message(chat_id, question.id, result_text)
    except Exception:
        pass
    return choice


async def handle_ask_number(msg, chat_id: int):
    """Test channel mein likha gaya number — pending sawaal ka jawab."""
    if not (msg.out or msg.sender_id in ask_allowed_ids):
        return
    pending = [e for e in ask_number_pending.get(chat_id, []) if not e["future"].done()]
    if not pending:
        return

    reply_to = getattr(msg, "reply_to_msg_id", None)
    entry = next((e for e in pending if reply_to and e["question_id"] == reply_to), None)
    if entry is None:
        entry = pending[0]   # reply nahi kiya to sabse purana pending sawaal

    number = int((msg.raw_text or "").strip())
    names = entry["names"]
    if number == 0:
        entry["future"].set_result(None)
    elif 1 <= number <= len(names):
        entry["future"].set_result(names[number - 1])
    else:
        print(f"🧪 Galat number: {number}")
        try:
            await client.send_message(
                chat_id, f"❌ Galat number. 0 se {len(names)} ke beech bhejo.", reply_to=msg.id
            )
        except Exception:
            pass


# ══════════════════════════════════════════════
#  BATCH MODE — kisi channel ki ids ke beech ki saari posts (normal posts ki tarah parallel)
#
#  Test channel mein likho:
#     /batch ch2 120 150      (ch2 ki id 120 se 150 tak)
#     /batch ch2 120          (sirf ek post)
#     /batchstop              (batch rok do)
# ══════════════════════════════════════════════
BATCH_PATTERN = re.compile(r"/batch\s+(\S+)\s+(\d+)(?:\s+(\d+))?", re.IGNORECASE)
batch_lock = asyncio.Lock()
batch_stop_event = asyncio.Event()


async def _batch_reply(chat_id: int, reply_to: int, text: str):
    try:
        return await safe_send_message(chat_id, text, reply_to=reply_to)
    except Exception as exc:
        print(f"⚠️ Batch reply nahi gaya: {exc}")
        return None


async def handle_batch_command(msg, chat_id: int):
    if not (msg.out or msg.sender_id in ask_allowed_ids):
        return
    text = (msg.raw_text or "").strip()

    if re.fullmatch(r"/batchstop", text, re.IGNORECASE):
        batch_stop_event.set()
        await _batch_reply(
            chat_id, msg.id,
            "⏹ Batch rok raha hoon (chal rahi post complete hone ke baad ruk jayega)",
        )
        return

    match = BATCH_PATTERN.fullmatch(text)
    if not match:
        await _batch_reply(
            chat_id, msg.id,
            "❌ Format: /batch <channel_name> <from_id> <to_id>\n"
            f"Names: {', '.join(sorted(route_by_name))}",
        )
        return

    name = match.group(1).lstrip("#@").lower()
    start = int(match.group(2))
    end = int(match.group(3) or start)
    if start > end:
        start, end = end, start

    route = route_by_name.get(name)
    if route is None or route.get("is_test"):
        await _batch_reply(
            chat_id, msg.id,
            f"❌ '{name}' naam ka channel nahi mila.\nNames: {', '.join(sorted(route_by_name))}",
        )
        return

    asyncio.create_task(run_batch(chat_id, msg.id, route, name, start, end))


async def run_batch(control_chat: int, command_id: int, route: dict, name: str, start: int, end: int):
    if batch_lock.locked():
        await _batch_reply(
            control_chat, command_id,
            f"⏳ Pehle ka batch chal raha hai — '{name}' {start}-{end} uske baad shuru hoga",
        )

    async with batch_lock:
        batch_stop_event.clear()
        source_chat = route["source_channel"]
        try:
            messages = [
                m async for m in client.iter_messages(
                    source_chat, min_id=start - 1, max_id=end + 1, reverse=True
                )
            ]
        except Exception as exc:
            await _batch_reply(control_chat, command_id, f"❌ Posts nahi mil payi: {exc}")
            return

        usable = [m for m in messages if m.photo and m.raw_text]
        if not usable:
            await _batch_reply(
                control_chat, command_id,
                f"❌ '{name}' mein {start}-{end} ke beech photo+text wali koi post nahi mili",
            )
            return

        total = len(usable)
        print(f"📦 Batch shuru | {name} | ids {start}-{end} | {total} posts")
        status = await _batch_reply(
            control_chat, command_id,
            f"▶️ Batch shuru: {name} | ids {start}-{end}\n"
            f"{total} posts (normal posts ki tarah parallel, max {MAX_PARALLEL_POSTS})",
        )

        counters = {"done": 0, "skipped": 0}
        status_lock = asyncio.Lock()

        async def run_one(msg):
            async with post_semaphore:
                if batch_stop_event.is_set():
                    counters["skipped"] += 1
                    return
                try:
                    resolved = resolve_route(source_chat, msg.raw_text)
                    if resolved is None:
                        counters["skipped"] += 1
                        return
                    event = SimpleNamespace(chat_id=source_chat, message=msg)
                    post_route[(source_chat, msg.id)] = resolved
                    # semaphore FIFO hai, isliye order id ke hisaab se hi register hota hai
                    await order_register(source_chat, msg.id, resolved[0])
                    print(f"📦 Batch {name}: post id={msg.id} shuru")
                    await process_post(event)
                except Exception as exc:
                    print(f"❌ Batch post id={msg.id} fail: {exc}")
            counters["done"] += 1
            if status is not None:
                async with status_lock:
                    try:
                        await client.edit_message(
                            control_chat, status.id,
                            f"📦 Batch {name}: {counters['done']}/{total} done (last id {msg.id})",
                        )
                    except Exception:
                        pass

        await asyncio.gather(*(run_one(m) for m in usable))

        stopped = batch_stop_event.is_set() and counters["skipped"] > 0
        end_text = (
            f"⏹ Batch ruka: {name} — {counters['done']}/{total} done" if stopped
            else f"✅ Batch complete: {name} — {counters['done']}/{total} posts"
        )
        print(end_text)
        await _batch_reply(control_chat, command_id, end_text)


async def ask_and_queue(event):
    msg = event.message
    chat_id = event.chat_id
    try:
        if bot_client is not None:
            name = await ask_destination(chat_id, msg)
        else:
            name = await ask_destination_by_number(chat_id, msg)
        if name is None:
            print(f"📥 Post skipped | id={msg.id} | chat={chat_id} | destination choose nahi hua")
            return
        resolved = resolve_route(chat_id, f"{msg.raw_text}\n#to {name}")
        if resolved is None:
            print(f"📥 Post skipped | id={msg.id} | chat={chat_id} | route resolve nahi hua")
            return
        await _enqueue_post(event, resolved)
    except Exception as exc:
        print(f"❌ ask_and_queue error | id={msg.id}: {exc}")


# ══════════════════════════════════════════════
#  DESTINATION ORDER (same order as source channel)
#
#  Har post ko queue mein aate waqt ek sequence number milta hai.
#  Destination post tabhi banti hai jab usi destination ki pehle
#  wali saari posts ban chuki hon (ya fail/skip ho chuki hon).
# ══════════════════════════════════════════════
ORDER_WAIT_TIMEOUT = 3600   # safety: itni der baad order ka wait chhod do
post_order_counter = 0
order_pending: dict[int, set[int]] = {}      # destination_channel -> unresolved seqs
post_seq: dict[tuple[int, int], int] = {}    # (source chat, msg id) -> seq
order_cond = asyncio.Condition()


async def order_register(chat_id: int, msg_id: int, route: dict | None):
    global post_order_counter
    if route is None:
        return
    async with order_cond:
        post_order_counter += 1
        post_seq[(chat_id, msg_id)] = post_order_counter
        order_pending.setdefault(route["destination_channel"], set()).add(post_order_counter)


async def order_resolve(destination_channel, seq):
    if seq is None:
        return
    async with order_cond:
        order_pending.get(destination_channel, set()).discard(seq)
        order_cond.notify_all()


async def order_wait_turn(destination_channel, seq):
    if seq is None:
        return

    def my_turn() -> bool:
        return not any(x < seq for x in order_pending.get(destination_channel, ()))

    async def wait_turn():
        async with order_cond:
            await order_cond.wait_for(my_turn)

    if my_turn():
        return
    print(f"⏳ Post #{seq} destination ke liye pehle wali posts ka wait kar rahi hai...")
    try:
        await asyncio.wait_for(wait_turn(), timeout=ORDER_WAIT_TIMEOUT)
        print(f"▶️ Post #{seq} ki baari aa gayi")
    except asyncio.TimeoutError:
        print(f"⚠️ Post #{seq} order wait timeout ({ORDER_WAIT_TIMEOUT}s) — aage badh raha hoon")


# ══════════════════════════════════════════════
#  STAGING + DESTINATION UPDATES
# ══════════════════════════════════════════════
def _normalize_caption_spacing(caption: str) -> str:
    return re.sub(r"(?:\r?\n[ \t]*){3,}", "\n\n", caption)


async def post_to_staging(thumb_path: str, caption: str, refs: dict):
    cap_text, cap_ents = build_caption(caption)
    sent = await safe_send_file(
        refs["staging_channel"],
        file=thumb_path,
        caption=cap_text,
        formatting_entities=cap_ents,
    )
    refs["staging_msg_id"] = sent.id
    print(f"✅ Staging post ho gaya (id: {sent.id})")


def _build_destination_caption(refs: dict) -> str:
    caption = _normalize_caption_spacing(refs["base_caption"])
    replacements = {}
    for _, link in refs["links"]:
        replacements[link] = refs["link_results"].get(link, PENDING_LINK_TEXT)
    if not replacements:
        return caption

    for link in sorted(replacements, key=len, reverse=True):
        anchor_pattern = re.compile(r"\[[^\]]*\]\(" + re.escape(link) + r"\)")
        caption = anchor_pattern.sub(lambda _: replacements[link], caption)

    pattern = re.compile(
        "|".join(re.escape(link) for link in sorted(replacements, key=len, reverse=True))
    )
    return pattern.sub(lambda match: replacements[match.group(0)], caption)


def _split_notification_caption(source_caption: str) -> tuple[str, str]:
    lines = source_caption.splitlines()
    lines = [
        line
        for index, line in enumerate(lines)
        if not _is_sample_video_link_line(lines, index)
        and not _is_simple_video_link_line(lines, index)
    ]
    quality_pattern = re.compile(
        r"(?<!\w)(?:144p|240p|360p|480p|720p|1080p|1440p|2160p|4k)(?!\w)",
        re.IGNORECASE,
    )
    start_index = next(
        (index for index, line in enumerate(lines) if quality_pattern.search(line)),
        len(lines),
    )
    prefix = "\n".join(lines[:start_index]).rstrip()
    quality_section = "\n".join(lines[start_index:])

    labels = []
    label_pattern = re.compile(
        r"(?<!\w)(?:144p|240p|360p|480p|720p|1080p|1440p|2160p|4k)(?!\w)"
        r"(?:\s*10\s*bit)?",
        re.IGNORECASE,
    )
    for match in label_pattern.finditer(quality_section):
        label = re.sub(r"\s+", " ", match.group(0)).lower().replace("10 bit", "10bit")
        if label not in labels:
            labels.append(label)

    qualities = ""
    if labels:
        combined_files = re.search(r"\bcombined\b", quality_section, re.IGNORECASE)
        if combined_files and "1080p" in labels:
            summary_labels = [label for label in labels if label != "1080p"]
            qualities = "👁‍🗨"
            if summary_labels:
                qualities += " " + " , ".join(summary_labels)
            qualities += " & 1080p and Combined Files"
        elif combined_files:
            qualities = "👁‍🗨 " + " , ".join(labels) + " and Combined Files"
        else:
            qualities = "👁‍🗨 " + " , ".join(labels)
        if re.search(r"premium qualit(?:y|ies)", quality_section, re.IGNORECASE):
            qualities += "  {Premium Qualities}"
    return prefix, qualities


def _build_notification_caption(refs: dict) -> str:
    caption_prefix, qualities = _split_notification_caption(refs["source_caption"])
    template = refs["notification_template"]
    if not template or "{caption_prefix}" not in template:
        template = (
            "{caption_prefix}\n\n"
            "{qualities}\n\n"
            "▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬\n"
            "      🍿 COMPLETE EPISODES 🍿\n\n"
            "⚜️Join  Below Link For Download👇\n"
            "{destination_link}\n"
            "{destination_link}"
        )
    caption = (
        template.replace("{caption_prefix}", caption_prefix)
        .replace("{qualities}", qualities)
        .replace("{destination_link}", refs["destination_link"])
    )
    return _normalize_caption_spacing(caption)


async def post_destination_notification(refs: dict):
    notification_channel = refs["notification_channel"]
    if notification_channel is None:
        return

    caption = _build_notification_caption(refs)
    cap_text, cap_ents = build_caption(caption, bold_lines=True)
    try:
        sent = await safe_send_file(
            notification_channel,
            file=refs["thumb_path"],
            caption=cap_text,
            formatting_entities=cap_ents,
        )
        refs["notification_msg_id"] = sent.id
        print(
            f"✅ Notification post sent to {notification_channel} (id: {sent.id})"
        )
    except Exception as exc:
        print(f"❌ Notification post failed: {exc}")


async def update_destination_link(refs: dict, link: str, short_link: str | None):
    async with refs["destination_lock"]:
        if short_link:
            refs["link_results"][link] = short_link

        if refs["destination_msg_id"] is None:
            if not short_link:
                return

            await order_wait_turn(refs["destination_channel"], refs.get("order_seq"))

            caption = _build_destination_caption(refs)
            cap_text, cap_ents = build_caption(
                caption, bold_lines=True, quote_quality_lines=True
            )
            print(f"🖼 Destination post image → {Path(refs['thumb_path']).name}")
            try:
                sent = await safe_send_file(
                    refs["destination_channel"],
                    file=refs["thumb_path"],
                    caption=cap_text,
                    formatting_entities=cap_ents,
                )
                refs["destination_msg_id"] = sent.id
                print(f"✅ Destination post created (id: {sent.id})")
                await post_destination_notification(refs)
                await forward_after_post_messages(refs)
                await order_resolve(refs["destination_channel"], refs.get("order_seq"))
            except Exception as exc:
                print(f"❌ Destination post failed: {exc}")
            return

        if not short_link:
            return

        caption = _build_destination_caption(refs)
        cap_text, cap_ents = build_caption(
            caption, bold_lines=True, quote_quality_lines=True
        )
        try:
            await client.edit_message(
                refs["destination_channel"],
                refs["destination_msg_id"],
                cap_text,
                formatting_entities=cap_ents,
            )
            print(f"✅ Destination updated for link: {link[:40]}")
        except Exception as exc:
            print(f"❌ Destination update failed for {link[:40]}: {exc}")


# ══════════════════════════════════════════════
#  IMAGE EDIT
# ══════════════════════════════════════════════
def is_image_dark(img: Image.Image, threshold: int = 127) -> bool:
    grayscale = img.convert("L")
    data      = list(grayscale.getdata())
    avg       = sum(data) / len(data)
    print(f"  Brightness: {avg:.1f} ({'dark' if avg < threshold else 'light'})")
    return avg < threshold


def remove_bg(logo_path: str, is_white_bg: bool) -> Image.Image:
    logo = Image.open(logo_path).convert("RGBA")
    data = np.array(logo)
    r, g, b, a = data[:,:,0], data[:,:,1], data[:,:,2], data[:,:,3]
    mask = (r > 220) & (g > 220) & (b > 220) if is_white_bg else (r < 35) & (g < 35) & (b < 35)
    data[mask, 3] = 0
    return Image.fromarray(data)


async def edit_image(msg) -> str | None:
    if not msg.media:
        return None

    path          = await msg.download_media(
        file=str(BASE_DIR / f"dl_{uuid.uuid4().hex}.jpg")
    )
    img           = Image.open(path).convert("RGBA")
    width, height = img.size

    crop_h        = height // 6
    img           = img.crop((0, 0, width, height - crop_h))
    width, height = img.size

    dark = is_image_dark(img)
    logo = remove_bg(LOGO_BLACK_PATH, is_white_bg=False) if dark else remove_bg(LOGO_WHITE_PATH, is_white_bg=True)
    print(f"  → {'White' if dark else 'Black'} logo")

    logo_w = int(width * LOGO_SIZE_RATIO)
    logo_h = int(logo.height * (logo_w / logo.width))
    logo   = logo.resize((logo_w, logo_h), Image.LANCZOS)

    sample_w = logo_w + LOGO_PADDING * 2
    sample_h = logo_h + LOGO_PADDING * 2
    gray_arr = np.array(img.convert("L"), dtype=np.float32)

    def sobel_edges(g):
        gx = np.abs(np.diff(g, axis=1, append=g[:, -1:]))
        gy = np.abs(np.diff(g, axis=0, append=g[-1:, :]))
        return gx + gy

    edges = sobel_edges(gray_arr)

    corner_regions = {
        "top_left":     edges[:sample_h,          :sample_w],
        "top_right":    edges[:sample_h,           width - sample_w:],
        "bottom_left":  edges[height - sample_h:, :sample_w],
        "bottom_right": edges[height - sample_h:, width - sample_w:],
    }

    best_corner = min(corner_regions, key=lambda k: corner_regions[k].mean())
    print(f"  → Best corner: {best_corner} (edge score: {corner_regions[best_corner].mean():.2f})")

    corner_positions = {
        "top_left":     (LOGO_PADDING,                   LOGO_PADDING),
        "top_right":    (width  - logo_w - LOGO_PADDING, LOGO_PADDING),
        "bottom_left":  (LOGO_PADDING,                   height - logo_h - LOGO_PADDING),
        "bottom_right": (width  - logo_w - LOGO_PADDING, height - logo_h - LOGO_PADDING),
    }
    paste_x, paste_y = corner_positions[best_corner]
    img.paste(logo, (paste_x, paste_y), logo)

    source_path = Path(path)
    new_path = source_path.with_name(f"edited_{source_path.stem}.jpg")
    img.convert("RGB").save(new_path, "JPEG", quality=95)
    print(f"✅ Image edited: {new_path}")

    try:
        os.remove(path)
    except Exception:
        pass

    return str(new_path)


def cleanup_image(path: str):
    try:
        os.remove(path)
    except Exception:
        pass


async def forward_after_post_messages(refs: dict):
    for index, message in enumerate(refs["after_post"], start=1):
        try:
            await safe_forward_messages(
                refs["destination_channel"],
                message["message_id"],
                message["from_channel"],
                drop_author=True,
            )
            print(f"✅ After-post message {index} forwarded")
        except Exception as exc:
            print(f"❌ After-post message {index} forward failed: {exc}")


# ══════════════════════════════════════════════
#  STEP 1 — BYPASS + FILES COLLECT
# ══════════════════════════════════════════════
async def bypass_and_collect(link: str, link_index: int, label: str):
    print(f"\n{'═'*50}")
    print(f"🔗 Link {link_index} ({label}) bypass shuru: {link}")

    try:
        async with bypass_bot_lock:
            print(f"🔒 bypass_bot_lock acquired for link {link_index}")
            bypassed_url = await bypass_link(link)
            print(f"🔓 bypass_bot_lock release for link {link_index}")

        if not bypassed_url:
            print(f"Link {link_index} bypass fail — skip")
            return None, None

        tg_url = await get_tg_deep_link(bypassed_url)
        if not tg_url:
            print(f"Link {link_index} tg:// fail — skip")
            return None, None

        async with file_bot_lock:
            print(f"🔒 file_bot_lock acquired for link {link_index}")
            collected_files, source_peer = await collect_files_from_bot(tg_url)
            print(f"🔓 file_bot_lock released for link {link_index}")

        if not collected_files:
            print(f"Link {link_index} files nahi mili — skip")
            return None, None

        print(f"✅ Link {link_index} ({label}) files ready ({len(collected_files)} files)")
        return collected_files, source_peer

    except Exception as e:
        print(f"❌ Link {link_index} unexpected error — skipping this link: {e}")
        return None, None


# ══════════════════════════════════════════════
#  STEP 2 — RENAMER + BATCH + SHORTEN + UPDATE
# ══════════════════════════════════════════════
async def renamer_and_post(
    link:            str,
    link_index:      int,
    label:           str,
    collected_files: list,
    source_peer,
    thumb_path:      str,
    refs:            dict,
):
    renamer_idx = await get_free_renamer_idx()
    print(f"🤖 {label} → Renamer #{renamer_idx+1} mila, shuru...")

    try:
        group_msgs = await send_to_renamer_and_collect(
            collected_files, source_peer, thumb_path, renamer_idx
        )
    except Exception as e:
        print(f"❌ {label} renamer error: {e}")
        await update_destination_link(refs, link, None)
        return
    finally:
        await release_renamer(renamer_idx)

    if not group_msgs:
        print(f"❌ {label} — group msgs nahi mile")
        await update_destination_link(refs, link, None)
        return

    try:
        short_link = await batch_shorten_and_update(group_msgs, refs["storage_bot"])
        if short_link:
            await update_destination_link(refs, link, short_link)
            print(f"✅ {label} pura hua!")
        else:
            print(f"❌ {label} batch/shorten fail")
            await update_destination_link(refs, link, None)

    except Exception as e:
        print(f"❌ {label} batch/shorten error: {e}")
        await update_destination_link(refs, link, None)


async def process_link(
    link: str,
    link_index: int,
    label: str,
    thumb_path: str,
    refs: dict,
):
    collected_files, source_peer = await bypass_and_collect(link, link_index, label)
    if not collected_files:
        await update_destination_link(refs, link, None)
        return

    await renamer_and_post(
        link,
        link_index,
        label,
        collected_files,
        source_peer,
        thumb_path,
        refs,
    )


# ══════════════════════════════════════════════
#  PROCESS POST
# ══════════════════════════════════════════════
async def process_post(event):
    order_seq = post_seq.pop((event.chat_id, event.message.id), None)
    resolved = post_route.pop((event.chat_id, event.message.id), None)
    if resolved is None:
        resolved = resolve_route(event.chat_id, event.message.raw_text or "")
    order_route = resolved[0] if resolved else None
    try:
        msg  = event.message
        if resolved is None:
            print(f"No channel routing configured for source {event.chat_id} — skip")
            return
        route, text = resolved

        links = extract_links(text)
        print(f"\nLinks extracted: {links}")

        if not links:
            print("No links — skip")
            return

        thumb_path = await edit_image(msg)
        if not thumb_path:
            print("Image nahi mili — skip")
            return

        print(f"🖼 Post msg_id={msg.id} chat={event.chat_id} → image {Path(thumb_path).name}")
        edited_text = edit_caption(text)

        refs = {
            "staging_channel": route["staging_channel"],
            "destination_channel": route["destination_channel"],
            "storage_bot": route["storage_bot"],
            "after_post": route["after_post"],
            "notification_channel": route["notification_channel"],
            "notification_template": route["notification_template"],
            "destination_link": route["destination_link"],
            "staging_msg_id": None,
            "destination_msg_id": None,
            "notification_msg_id": None,
            "source_caption": text,
            "base_caption": edited_text,
            "thumb_path": thumb_path,
            "links": links,
            "link_results": {},
            "destination_lock": asyncio.Lock(),
            "order_seq": order_seq,
        }

        await post_to_staging(thumb_path, edited_text, refs)

        print(f"📋 Links to process ({len(links)}): {[lbl for lbl, _ in links]}")

        async def process_link_safely(idx: int, label: str, url: str):
            try:
                await process_link(url, idx, label, thumb_path, refs)
            except Exception as exc:
                print(f"❌ {label} link task failed: {exc}")
                try:
                    await update_destination_link(refs, url, None)
                except Exception as update_exc:
                    print(f"❌ {label} destination update failed: {update_exc}")

        await asyncio.gather(
            *(
                process_link_safely(idx, label, url)
                for idx, (label, url) in enumerate(links, start=1)
            )
        )

        print(f"\n{'═'*50}")
        print("✅ Saari links done!")

        cleanup_image(thumb_path)

        print("✅ Sab kuch ho gaya!")

    except Exception as e:
        print(f"process_post error: {e}")
    finally:
        # Post khatam / fail / skip — agli posts ko aage badhne do
        if order_route is not None:
            await order_resolve(order_route["destination_channel"], order_seq)


# ══════════════════════════════════════════════
#  QUEUE WORKER
# ══════════════════════════════════════════════
post_queue = asyncio.Queue()


async def process_post_with_semaphore(event):
    async with post_semaphore:
        await process_post(event)


async def queue_worker():
    active_tasks: set[asyncio.Task] = set()

    while True:
        event = await post_queue.get()
        print(f"\n📋 Post uthaya | Queue size: {post_queue.qsize()}")

        if len(active_tasks) >= MAX_PARALLEL_POSTS:
            done, active_tasks = await asyncio.wait(
                active_tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            active_tasks = set(active_tasks)
            for completed in done:
                if completed.cancelled():
                    print("Queue worker: queued post task was cancelled")
                    continue
                error = completed.exception()
                if error:
                    print(f"Queue worker task error: {error}")

        task = asyncio.create_task(
            process_post_with_semaphore(event),
            name=f"post-{event.chat_id}-{event.message.id}",
        )
        active_tasks.add(task)

        chat_id = event.chat_id
        message_id = event.message.id

        def post_task_done(completed: asyncio.Task):
            active_tasks.discard(completed)
            post_queue.task_done()
            if completed.cancelled():
                print(f"Queue worker: post task cancelled | chat={chat_id} | msg={message_id}")
                return
            error = completed.exception()
            if error:
                print(
                    f"Queue worker: post task failed | chat={chat_id} "
                    f"| msg={message_id} | error={error}"
                )
            else:
                print(
                    f"Queue worker: post task completed | chat={chat_id} "
                    f"| msg={message_id}"
                )

        task.add_done_callback(post_task_done)


# ══════════════════════════════════════════════
#  EVENT HANDLER
# ══════════════════════════════════════════════
@client.on(events.NewMessage(chats=source_channels))
async def handler(event):
    await source_checkpoints_ready.wait()
    await queue_source_message(event)


async def queue_source_message(event):
    msg = event.message
    chat_id = event.chat_id
    if msg.id <= startup_message_ids.get(chat_id, 0):
        return
    if msg.id <= last_checked_message_ids.get(chat_id, 0):
        return

    key = (chat_id, msg.id)
    if key in processed:
        return
    processed.add(key)

    source_route = channel_routes.get(chat_id)
    if source_route is not None and source_route.get("is_test") and not msg.photo:
        # test channel: number reply (destination choose karna) ya hamara apna sawaal
        raw = (msg.raw_text or "").strip()
        if re.fullmatch(r"\d{1,2}", raw):
            await handle_ask_number(msg, chat_id)
        elif raw.lower().startswith("/batch"):
            await handle_batch_command(msg, chat_id)
        return

    if not msg.photo or not msg.raw_text:
        print(
            f"📥 Post skipped | id={msg.id} | chat={chat_id} "
            f"| photo={bool(msg.photo)} | text={bool(msg.raw_text)}"
        )
        return
    if (
        source_route is not None
        and source_route.get("is_test")
        and route_by_name
        and not DEST_TAG_PATTERN.search(msg.raw_text)
    ):
        print(f"🧪 Test channel post (id: {msg.id}) — destination poochh raha hoon")
        asyncio.create_task(ask_and_queue(event))
        return

    resolved = resolve_route(chat_id, msg.raw_text)
    if resolved is None:
        print(f"📥 Post skipped | id={msg.id} | chat={chat_id} | route resolve nahi hua")
        return
    await _enqueue_post(event, resolved)


async def _enqueue_post(event, resolved):
    msg = event.message
    chat_id = event.chat_id
    post_route[(chat_id, msg.id)] = resolved
    print(f"📥 Naya post (id: {msg.id}) | Queue: {post_queue.qsize() + 1}")
    await order_register(chat_id, msg.id, resolved[0])
    await post_queue.put(event)


async def initialize_source_checkpoints():
    for chat_id in source_channels:
        try:
            latest_messages = await client.get_messages(chat_id, limit=1)
        except Exception as exc:
            raise RuntimeError(
                f"Could not establish startup checkpoint for source channel {chat_id}"
            ) from exc

        latest_message_id = latest_messages[0].id if latest_messages else 0
        startup_message_ids[chat_id] = latest_message_id
        last_checked_message_ids[chat_id] = latest_message_id
        print(
            f"Source checkpoint set | chat={chat_id} | message_id={latest_message_id}"
        )

    source_checkpoints_ready.set()


async def poll_source_channels():
    while True:
        for chat_id in source_channels:
            cursor = last_checked_message_ids[chat_id]
            try:
                async for msg in client.iter_messages(
                    chat_id,
                    min_id=cursor,
                    reverse=True,
                ):
                    if msg.id <= last_checked_message_ids[chat_id]:
                        continue

                    await queue_source_message(
                        SimpleNamespace(chat_id=chat_id, message=msg)
                    )
                    last_checked_message_ids[chat_id] = msg.id
                    processed.discard((chat_id, msg.id))
            except Exception as exc:
                print(
                    f"Source polling failed | chat={chat_id} | after_id="
                    f"{last_checked_message_ids[chat_id]} | error={exc}"
                )

        await asyncio.sleep(SOURCE_POLL_INTERVAL)


# ══════════════════════════════════════════════
#  ENTRY POINT
# ══════════════════════════════════════════════
async def main():
    await client.connect()
    if not await client.is_user_authorized():
        if TELEGRAM_SESSION_STRING:
            raise RuntimeError(
                "TELEGRAM_SESSION_STRING is invalid or no longer authorized. "
                "Generate a new session string and update the Railway variable."
            )
        if not sys.stdin.isatty():
            raise RuntimeError(
                "Telegram login is required, but this process has no interactive terminal. "
                "Run generate_session.py locally and set TELEGRAM_SESSION_STRING in Railway."
            )
        await client.start()
    print("Bot started!")
    global bot_client
    me = await client.get_me()
    ask_allowed_ids.update({me.id} | ASK_ALLOWED_IDS)
    if ASK_BOT_TOKEN:
        bot_client = TelegramClient(StringSession(), api_id, api_hash)
        await bot_client.start(bot_token=ASK_BOT_TOKEN)
        bot_client.add_event_handler(on_ask_callback, events.CallbackQuery())
        print(f"✅ Ask bot (buttons) ready (allowed ids: {sorted(ask_allowed_ids)})")
    else:
        print("✅ Test channel: number reply mode (no helper bot)")
    asyncio.create_task(queue_worker())
    await initialize_source_checkpoints()
    asyncio.create_task(poll_source_channels())
    await client.run_until_disconnected()


asyncio.run(main())