"""
Generate a Pyrogram SESSION_STRING for Steam Hub.

Run this on YOUR OWN computer / phone terminal, never share the output
with anyone (not even in chat). The session string = full access to your
Telegram account. Paste it only into your hosting panel's env variables.

Steps:
  1. Get API_ID + API_HASH from https://my.telegram.org -> API development tools
  2. pip install pyrogram tgcrypto
  3. python generate_session.py
  4. Enter phone number, the code Telegram sends, and 2FA password if set.
"""

import asyncio

from pyrogram import Client


async def main():
    api_id = int(input("API_ID: ").strip())
    api_hash = input("API_HASH: ").strip()
    async with Client("steamhub-gen", api_id=api_id, api_hash=api_hash, in_memory=True) as app:
        me = await app.get_me()
        print(f"\nLogged in as {me.first_name} (id {me.id})")
        print("\nSESSION_STRING (copy this into hosting env only, never share):\n")
        print(await app.export_session_string())
        print("\nDone. Keep it secret like a password.")


if __name__ == "__main__":
    asyncio.run(main())
