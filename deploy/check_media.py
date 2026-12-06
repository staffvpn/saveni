"""Check the installed media handlers on the VPS without sending Telegram messages."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from media import MediaError, fetch, search_songs


async def check_file(source, action, url):
    with TemporaryDirectory() as work:
        files, description = await fetch(url, source, Path(work), action)
        if description:
            return f"description, {len(description)} characters"
        if not files:
            raise MediaError("источник не вернул файл")
        return ", ".join(f"{item.suffix}: {item.stat().st_size} bytes" for item in files)


async def check_search():
    tracks = await search_songs("ChipaChip Old School")
    sources = sorted({source for _, source, _, _ in tracks})
    if "youtube" not in sources:
        raise MediaError("поиск отдал результаты только из " + ", ".join(sources))
    return f"{len(tracks)} results, " + ", ".join(sources)


async def report(label, test):
    try:
        result = await asyncio.wait_for(test, 100)
    except MediaError as error:
        print(f"{label} | FAIL | {error}")
    except TimeoutError:
        print(f"{label} | FAIL | timeout")
    except Exception as error:
        print(f"{label} | FAIL | {type(error).__name__}")
    else:
        print(f"{label} | OK | {result}")


async def main():
    youtube = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    checks = [
        ("YouTube search", check_search()),
        ("YouTube MP3", check_file("youtube", "audio", youtube)),
        ("YouTube video", check_file("youtube", "360", youtube)),
        ("YouTube text", check_file("youtube", "text", youtube)),
        ("YouTube cover", check_file("youtube", "thumbnail", youtube)),
        ("SoundCloud MP3", check_file("soundcloud", "audio",
            "https://api.soundcloud.com/tracks/soundcloud%3Atracks%3A2016755567")),
        ("Instagram Reels", check_file("instagram", "video",
            "https://www.instagram.com/reel/DgXnq0_g5bZ/")),
        ("VK audio", check_file("vk_music", "audio", "https://vk.ru/audio456326545_456241427")),
        ("Yandex Music", check_file("yandex", "audio",
            "https://music.yandex.ru/album/20446342/track/97578203")),
    ]
    slots = asyncio.Semaphore(3)

    async def limited(label, test):
        async with slots:
            await report(label, test)

    await asyncio.gather(*(limited(label, test) for label, test in checks))


if __name__ == "__main__":
    asyncio.run(main())
