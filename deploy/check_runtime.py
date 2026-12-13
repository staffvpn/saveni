"""Read-only checks in the service environment. Never log URLs containing credentials."""

import asyncio
import os

import aiohttp
from aiogram import Bot

from bot import EnvironmentSession


async def main():
    async with asyncio.timeout(35):
        async with Bot(os.environ["BOT_TOKEN"], session=EnvironmentSession()) as client:
            me = await client.get_me()
            if (me.username or "").casefold() != "savenibot":
                raise RuntimeError("Unexpected bot")
            menu = await client.get_chat_menu_button()
            url = os.environ.get("WEBAPP_URL", "").strip()
            if not url or not getattr(menu, "web_app", None) or menu.web_app.url != url:
                raise RuntimeError("Playlist menu unavailable")
            print("Telegram getMe and playlist menu verified")
        async with aiohttp.ClientSession(trust_env=True) as session:
            port = int(os.getenv("WEBAPP_PORT", "8080"))
            async with session.get(f"http://127.0.0.1:{port}/api/playlist") as response:
                if response.status != 401:
                    raise RuntimeError("Unexpected playlist response")
            print("Playlist rejects anonymous requests")
        print("Configured catalogs:", ", ".join(name for name, key in [
            ("Yandex", "YANDEX_MUSIC_TOKEN"), ("VK", "VK_AUDIO_TOKEN"), ("AudD", "AUDD_TOKEN")
        ] if os.getenv(key)) or "public sources only")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as error:
        raise SystemExit(f"Runtime check failed ({type(error).__name__})") from None
