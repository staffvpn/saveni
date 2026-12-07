"""Check the installed media handlers on the VPS without sending Telegram messages."""

import asyncio
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import urlopen, urlretrieve

from media import MediaError, fetch, fetch_recognized_track, identify, published_music_title, search_songs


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
    url = next(url for url, source, _, _ in tracks if source == "youtube")
    audio = await check_file("youtube", "audio", url)
    return f"{len(tracks)} results, {', '.join(sources)}; selected {audio}"


async def check_shazam():
    with TemporaryDirectory() as work:
        directory = Path(work)
        sample = directory / "Gloria.ogg"
        await asyncio.to_thread(urlretrieve,
            "https://raw.githubusercontent.com/shazamio/ShazamIO/master/examples/data/Gloria.ogg",
            sample)
        track = await identify(sample, None, directory)
        if not track or track.name != "Gloria Gaynor — I Will Survive":
            raise MediaError("контрольный трек не распознан")
        file, _ = await fetch_recognized_track(track, directory)
        duration = float(await asyncio.to_thread(subprocess.check_output,
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(file)], text=True))
        if file.suffix != ".mp3" or duration < 150 or file.stat().st_size > 20 * 1024 * 1024:
            raise MediaError("не получен полный MP3 для плеера")
        return f"{track.name}; full MP3 {duration:.1f}s"


async def check_yandex_fallback():
    url = "https://music.yandex.ru/album/20446342/track/97578203"
    title = await published_music_title(url, "yandex")
    if not title or "UNBREAKABLE" not in title:
        raise MediaError("не удалось определить название по ссылке")
    tracks = await search_songs(title)
    for candidate, source, _, _ in tracks[:3]:
        try:
            return f"{title}; {source}; " + await check_file(source, "audio", candidate)
        except MediaError:
            continue
    return f"{title}; {len(tracks)} matching results, full MP3 unavailable"


async def check_vk_api():
    base = "https://api.vk.com/method/"
    calls = {
        "users.get": "user_ids=456326545",
        "audio.getById": "audios=456326545_456241427",
    }

    def probe(method, query):
        try:
            with urlopen(f"{base}{method}?v=5.199&{query}", timeout=10) as response:
                payload = json.load(response)
        except HTTPError as error:
            return f"{method}: HTTP {error.code}"
        code = payload.get("error", {}).get("error_code")
        return f"{method}: VK error {code}" if code else f"{method}: response returned"

    results = await asyncio.gather(*(asyncio.to_thread(probe, m, q) for m, q in calls.items()))
    return "; ".join(results)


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


async def check_spotify():
    from media import spotify_titles
    results = []
    for kind, url in (("track", "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"),
                      ("album", "https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy"),
                      ("playlist", "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M")):
        titles = await spotify_titles(url)
        results.append(f"{kind} {len(titles)}: {titles[0]}")
    return "; ".join(results)


async def check_playlists():
    from media import collection_items
    results = []
    for source, url in (("spotify", "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"),
                        ("youtube", "https://www.youtube.com/playlist?list=PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI"),
                        ("soundcloud", "https://soundcloud.com/user953029924/sets/set-music")):
        try:
            items = await collection_items(url, source)
            results.append(f"{source} {len(items)}: {items[0][2] if items else '-'}")
        except Exception as error:
            import traceback
            frame = traceback.extract_tb(error.__traceback__)[-1]
            results.append(f"{source} {type(error).__name__}: {error} at {frame.name}:{frame.lineno}")
    return "; ".join(results)


async def probe_hitmos():
    import aiohttp, re
    async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=20),
                                     headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0"}) as session:
        async with session.get("https://hitmos.me/search", params={"q": "скриптонит вечеринка"}) as response:
            html = await response.text(errors="replace")
            info = f"status {response.status} url {response.url} len {len(html)}"
    at = html.find(".mp3")
    chunk = html[max(0, at - 1500):at + 300] if at > -1 else html[:1500]
    forms = re.findall(r'<form[^>]*>', html)[:3]
    return info + " forms " + " ".join(forms) + " SNIPPET " + re.sub(r"\s+", " ", chunk)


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
        ("Spotify without keys", check_spotify()),
        ("Playlists", check_playlists()),
        ("Hitmos probe", probe_hitmos()),
        ("Shazam", check_shazam()),
        ("VK API without credentials", check_vk_api()),
        ("VK audio", check_file("vk_music", "audio", "https://vk.ru/audio456326545_456241427")),
        ("Yandex fallback", check_yandex_fallback()),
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
