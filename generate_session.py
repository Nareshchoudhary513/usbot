import asyncio
import os

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession


load_dotenv()


async def main():
    api_id = int(os.environ["API_ID"])
    api_hash = os.environ["API_HASH"]
    client = TelegramClient(StringSession(), api_id, api_hash)

    await client.start()
    try:
        print("\nCopy this session string directly into Railway's TELEGRAM_SESSION_STRING variable.")
        print("Treat it like your Telegram password; never share it or commit it to GitHub.\n")
        print(client.session.save())
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
