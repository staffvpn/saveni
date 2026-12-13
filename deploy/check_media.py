"""Check the installed media handlers on the VPS without sending Telegram messages."""

import asyncio
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import urlopen, urlretrieve

from media import (
    MediaError, audio_info, fetch, fetch_from_label, fetch_recognized_track, identify, identify_post,
    inspect_gallery, published_music_title, search_songs,
)


async def check_file(source, action, url):
    with TemporaryDirectory() as work:
        files, description = await fetch(url, source, Path(work), action)
        if description:
            return f"description, {len(description)} characters"
        if not files:
            raise MediaError("источник не вернул файл")
        return ", ".join(f"{item.suffix}: {item.stat().st_size} bytes" for item in files)


async def check_search():
    tracks = await search_songs("Rick Astley Never Gonna Give You Up")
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


async def check_reel_song():
    """Exercise the recognition button without touching the bot's DB or Telegram."""
    with TemporaryDirectory() as work:
        directory = Path(work)
        url = "https://www.instagram.com/reel/CDUMkliABpa/"
        _, actions = await inspect_gallery(url)
        if "recognize" not in actions:
            raise MediaError("Нет кнопки распознавания для Reel.")
        track = await identify_post(url, "instagram", None, directory)
        if not track or track.title.casefold() != "womxn":
            raise MediaError("Контрольный Reel не распознан.")
        path, _ = await fetch_recognized_track(track, directory)
        codec, duration = await audio_info(path)
        if codec != "mp3" or not 225 <= duration <= 245:
            raise MediaError("Не получен полный MP3 из контрольного Reel.")
        return f"{track.name}, {duration:.1f}s"


async def check_yandex_fallback():
    url = "https://music.yandex.ru/album/20446342/track/97578203"
    title = await published_music_title(url, "yandex")
    if not title or "UNBREAKABLE" not in title:
        raise MediaError("не удалось определить название по ссылке")
    with TemporaryDirectory() as work:
        path = await fetch_from_label(title, Path(work))
        _, duration = await audio_info(path)
        return f"{title}; MP3 {duration:.1f}s"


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


async def youtube_diag():
    from media import js_runtime, spotify_reference, spotify_track_info, best_matches, ytdlp
    import subprocess, sys, aiohttp, tempfile
    out = [f"JS {js_runtime()}"]
    url = "https://open.spotify.com/track/314Yxdn9TQRryVBrhzHl9C"
    kind, ident = spotify_reference(url)
    async with aiohttp.ClientSession(trust_env=True) as session:
        title, artist = await spotify_track_info(session, url, ident)
    out.append(f"SPOTIFY {artist} - {title}")
    candidates = await best_matches(f"{artist} {title}", 6)
    for link, source, name, performer in candidates[:4]:
        if source != "youtube":
            out.append(f"CAND {source} {name}|{performer}")
            continue
        with tempfile.TemporaryDirectory() as work:
            r = subprocess.run([*ytdlp(), "--paths", work, "-o", "%(id)s.%(ext)s", "--no-playlist", "--max-filesize", "49M",
                                "-f", "bestaudio[format_id!*=preview]/best[format_id!*=preview]", "-x", "--audio-format", "mp3",
                                "--", link], capture_output=True, text=True, timeout=180)
            files = [p.name for p in Path(work).iterdir()]
        err = " | ".join(l for l in r.stderr.splitlines() if "ERROR" in l or "WARN" in l)[-500:]
        out.append(f"YT {name}|{performer} exit {r.returncode} files {files} {err}")
    return " /// ".join(out)


async def main():
    youtube = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    checks = [
        ("YouTube diag", youtube_diag()),
        ("YouTube search", check_search()),
        ("YouTube MP3", check_file("youtube", "audio", youtube)),
        ("YouTube video", check_file("youtube", "360", youtube)),
        ("YouTube text", check_file("youtube", "text", youtube)),
        ("YouTube cover", check_file("youtube", "thumbnail", youtube)),
        ("SoundCloud MP3", check_file("soundcloud", "audio",
            "https://api.soundcloud.com/tracks/soundcloud%3Atracks%3A2016755567")),
        ("Instagram Reels", check_file("instagram", "video",
            "https://www.instagram.com/reel/DgXnq0_g5bZ/")),
        ("Instagram song", check_reel_song()),
        ("Spotify without keys", check_spotify()),
        ("Playlists", check_playlists()),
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
