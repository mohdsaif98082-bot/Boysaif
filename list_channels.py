"""
List your Telegram channels with their CHANNEL_ID for Steam Hub.

Run locally with the same API_ID / API_HASH / SESSION_STRING you will put
in hosting env. It prints every channel your account is in, like:
  -1001234567890   My Database Channel
Copy the id of your private database channel into CHANNEL_ID env.

Usage:
  pip install pyrogram tgcrypto
  python list_channels.py
"""

import asyncio
import os

from pyrogram import Client
from pyrogram.enums import ChatType


async def main():
    api_id = int(os.getenv("API_ID") or input("API_ID: ").strip())
    api_hash = os.getenv("API_HASH") or input("API_HASH: ").strip()
    session = os.getenv("SESSION_STRING") or input("SESSION_STRING: ").strip()
    async with Client("steamhub-list", api_id=api_id, api_hash=api_hash,
                      session_string=session, in_memory=True) as app:
        print("\nYour channels (CHANNEL_ID  ->  name):\n")
        async for dialog in app.get_dialogs():
            chat = dialog.chat
            if chat.type == ChatType.CHANNEL:
                print(f"  {chat.id}   {chat.title}")
        print("\nCopy your database channel's id into CHANNEL_ID env.")


if __name__ == "__main__":
    asyncio.run(main())
