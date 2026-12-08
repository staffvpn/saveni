import asyncio
import json
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import getproxies, proxy_bypass

import aiohttp
from shazamio import Shazam
from yandex_music import ClientAsync
from yandex_music.exceptions import InvalidBitrateError, UnauthorizedError, YandexMusicError
from yandex_music.utils.request_async import Request


SOURCES = {
    "youtube": {"youtube.com", "youtu.be"},
    "instagram": {"instagram.com"},
    "soundcloud": {"soundcloud.com"},
    "archive": {"archive.org"},
    "lmusic": {"lmusic.kz"},
    "bandcamp": {"bandcamp.com"},
    "audius": {"audius.co"},
    "jamendo": {"jamendo.com"},
    "spotify": {"open.spotify.com"},
    "yandex": {"music.yandex.ru", "music.yandex.com", "music.yandex.kz"},
    "pinterest": {"pinterest.com", "pin.it"},
    "tiktok": {"tiktok.com"},
    "vk": {"vk.com", "vkvideo.ru", "vk.ru"},
    "x": {"x.com", "twitter.com"},
    "reddit": {"reddit.com", "redd.it"},
    "telegram": {"t.me", "telegram.me"},
}
TELEGRAM_POST = re.compile(r"/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})/(\d+)/?")
VIDEOS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
GALLERIES = {"instagram", "pinterest", "tiktok", "x", "reddit"}
MUSIC = {"soundcloud", "spotify", "yandex", "vk_music", "archive", "lmusic", "bandcamp", "audius", "jamendo"}
PICTURES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}
MAX_UPLOAD = 49 * 1024 * 1024
MAX_ITEMS = 25
PLAYLIST_LIMIT = 100
URL = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)


class MediaError(Exception):
    pass


def source_for(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.username or parts.password or parts.port is not None:
            return None
    except ValueError:
        return None
    for source, domains in SOURCES.items():
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return source
    return None


def find_link(text):
    for match in URL.finditer(text):
        url = match.group().rstrip(".,!?:;)]}")
        source = source_for(url)
        if source == "telegram":
            post = TELEGRAM_POST.fullmatch(urlsplit(url).path)
            if not post:
                continue
            return f"https://t.me/{post[1]}/{post[2]}", source
        if source:
            if source == "instagram":
                post = re.fullmatch(r"/(reels?|p|tv)/([A-Za-z0-9_-]+)/?", urlsplit(url).path)
                if post:
                    kind, shortcode = post.groups()
                    url = f"https://www.instagram.com/{'reel' if kind == 'reels' else kind}/{shortcode}/"
            if source == "vk" and (
                re.search(r"(?:^|[/=?&])audio(?:-?\d|s(?:[/?&#]|$)|[?&#]|$)", url)
                or "/music/" in urlsplit(url).path or "/playlist/" in urlsplit(url).path
            ):
                source = "vk_music"
            elif source == "vk" and re.search(r"(?:/|[?&]w=)wall-?\d+_\d+", url):
                source = "vk_wall"
            return url, source
    return None


async def run(*args, timeout=100, allow_failure=False):
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL if allow_failure else asyncio.subprocess.PIPE,
    )
    try:
        output, errors = await asyncio.wait_for(process.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode and not allow_failure:
        raise MediaError(source_error(errors.decode("utf-8", errors="replace")))
    return output


def source_error(errors):
    details = errors.casefold()
    if "tunnel connection failed" in details and "403" in details:
        return "Сервер бота не может подключиться к этой площадке: сетевой прокси возвращает 403."
    if "drm protected" in details:
        return "Площадка отдаёт эту запись только с DRM-защитой. Полный MP3 недоступен."
    if "requested format is not available" in details:
        return "Площадка не отдала полный аудиофайл для этой записи."
    if "http error 403" in details:
        return "Площадка отклонила запрос на скачивание файла (403)."
    if "http error 451" in details:
        return "Площадка не выдаёт запись с этого сервера (451)."
    if "postprocessing" in details or "ffmpeg not found" in details:
        return "Аудио получено, но конвертация в MP3 завершилась ошибкой."
    return "Источник не отдал файл. Проверьте доступность публикации."


def js_runtime():
    """YouTube needs a JS runtime for its challenges; Deno ships in the venv via pip."""
    data = os.getenv("DATA_DIR")
    if data:
        os.environ.setdefault("DENO_DIR", str(Path(data) / "deno"))
    os.environ.setdefault("DENO_NO_UPDATE_CHECK", "1")
    bundled = Path(sys.executable).with_name("deno")
    if bundled.exists():
        return f"deno:{bundled}"
    found = shutil.which("deno")
    return f"deno:{found}" if found else "node"


def ytdlp():
    return (sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-warnings",
            "--compat-options", "no-certifi", "--no-cache-dir", "--socket-timeout", "15", "--retries", "1",
            "--js-runtimes", js_runtime(), "--no-progress")


async def gallery_info(url):
    output = await run(sys.executable, "-m", "gallery_dl", "--ignore-config", "-j",
                       "--range", "1-26", "--", url, allow_failure=True)
    try:
        records = json.loads(output)
    except ValueError:
        return [], ""
    if not isinstance(records, list):
        return [], ""
    items = [row for row in records if isinstance(row, list) and len(row) == 3 and row[0] == 3
             and isinstance(row[1], str) and isinstance(row[2], dict)]
    description = next((str(row[2][key]) for row in items
                        for key in ("description", "caption", "content")
                        if isinstance(row[2], dict) and isinstance(row[2].get(key), str)
                        and row[2][key].strip()), "")
    return items, description


async def inspect_gallery(url):
    items, description = await gallery_info(url)
    extensions = [
        "." + str(metadata["extension"]).lower().lstrip(".")
        if metadata.get("extension") else Path(urlsplit(link).path).suffix.lower()
        for _, link, metadata in items
    ]
    photos = sum(ext in PICTURES for ext in extensions)
    videos = sum(ext in {".mp4", ".mkv", ".webm", ".mov", ".m4v"} for ext in extensions)
    audio = any(ext in {".mp3", ".m4a", ".aac", ".opus", ".ogg"} for ext in extensions)
    if photos or videos or audio:
        details = items[0][2]
        audio = audio or bool(videos)
    else:
        details = await ytdlp_metadata(url)
        entries = details.get("entries")
        entries = entries if isinstance(entries, list) else [details]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            formats = entry.get("formats") or [entry]
            has_video = any(isinstance(fmt, dict) and (
                fmt.get("vcodec") not in {None, "none"} or
                (fmt.get("ext") in {"mp4", "webm", "mov", "m4v"} and fmt.get("vcodec") != "none")
            ) for fmt in formats)
            videos += has_video
            audio = audio or any(isinstance(fmt, dict) and (
                fmt.get("acodec") not in {None, "none"} or fmt.get("ext") in {"mp3", "m4a", "aac", "opus"}
                or (has_video and fmt.get("vcodec") != "none" and fmt.get("acodec") is None)
            ) for fmt in formats)
        description = description or details.get("description") or ""
    if not (photos or videos or audio or description):
        raise MediaError("Не удалось получить вложения публикации. Проверьте, что ссылка открывается без входа.")
    author = next((str(value) for value in (details.get("username"), details.get("owner"),
                                          details.get("channel"), details.get("uploader"))
                   if isinstance(value, str) and value.strip()), "")
    if author:
        author = author.strip()[:80]
        if re.fullmatch(r"[a-zA-Z0-9._]+", author):
            author = "@" + author
    parts = []
    if videos:
        parts.append(f"{videos} видео")
    if photos:
        parts.append(f"{photos} фото")
    if audio and not videos:
        parts.append("есть звук")
    if description:
        parts.append("есть текст")
    summary = ", ".join(parts)
    if author:
        summary = f"{author} · {summary}"
    available = {action for action, present in (
        ("video", videos), ("photos", photos), ("text", description),
        ("audio", audio), ("recognize", audio),
    ) if present}
    if photos + videos + bool(audio) + bool(description) > 1:
        available.add("all")
    return f"{summary}\n\nЧто прислать?", available


def html_text(fragment):
    fragment = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.IGNORECASE)
    fragment = re.sub(r"<img[^>]*\balt=\"([^\"]*)\"[^>]*>", r"\1", fragment)
    return unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


async def telegram_post(url):
    """Read a public channel post through Telegram's embed page."""
    try:
        async with aiohttp.ClientSession(
            trust_env=True, timeout=aiohttp.ClientTimeout(total=15),
            headers={"User-Agent": "Mozilla/5.0 (compatible; SaveniBot)"},
        ) as session:
            async with session.get(url, params={"embed": "1", "mode": "tme"}) as response:
                if response.status != 200:
                    raise MediaError("Telegram не открыл этот пост.")
                html = (await response.content.read(3 * 1024 * 1024)).decode("utf-8", errors="replace")
    except (aiohttp.ClientError, TimeoutError):
        raise MediaError("Telegram сейчас не отвечает. Попробуйте позже.") from None
    if "tgme_widget_message_error" in html or "js-widget_message" not in html:
        raise MediaError("Пост не найден. Бот читает только публичные каналы.")
    match = re.search(r'<div class="tgme_widget_message_text js-message_text[^"]*"[^>]*>(.*?)</div>',
                      html, re.S)
    text = html_text(match[1]) if match else ""
    photos = re.findall(
        r"tgme_widget_message_photo_wrap[^>]*?background-image:url\('(https://[^']+)'\)", html)
    videos = re.findall(r'<video[^>]+src="(https://[^"]+)"', html)
    return text, list(dict.fromkeys(photos)), list(dict.fromkeys(videos))


async def download_urls(items, directory):
    files = []
    async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=120)) as session:
        for index, (link, extension) in enumerate(items[:MAX_ITEMS], start=1):
            target = directory / f"{index:02d}{extension}"
            try:
                async with session.get(link) as response:
                    if response.status != 200:
                        continue
                    size = 0
                    with target.open("wb") as handle:
                        async for chunk in response.content.iter_chunked(256 * 1024):
                            size += len(chunk)
                            if size > MAX_UPLOAD:
                                break
                            handle.write(chunk)
            except (aiohttp.ClientError, TimeoutError):
                target.unlink(missing_ok=True)
                continue
            if 0 < size <= MAX_UPLOAD:
                files.append(target)
            else:
                target.unlink(missing_ok=True)
    return files


async def inspect_telegram(url):
    text, photos, videos = await telegram_post(url)
    if not (text or photos or videos):
        raise MediaError("В этом посте нет текста или вложений, которые можно скачать.")
    parts = [part for part, present in (
        (f"{len(videos)} видео", videos), (f"{len(photos)} фото", photos), ("есть текст", text),
    ) if present]
    available = {action for action, present in (
        ("video", videos), ("photos", photos), ("text", text), ("audio", videos), ("recognize", videos),
    ) if present}
    if len(photos) + len(videos) + bool(text) > 1:
        available.add("all")
    return f"Пост Telegram · {', '.join(parts)}\n\nЧто прислать?", available


async def fetch_telegram(url, directory, action):
    text, photos, videos = await telegram_post(url)
    if action == "text":
        if not text:
            raise MediaError("В этом посте нет текста.")
        return [], text
    wanted = []
    if action not in {"video", "audio", "recognize"}:
        wanted += [(link, ".jpg") for link in photos]
    if action != "photos":
        wanted += [(link, ".mp4") for link in videos]
    files = await download_urls(wanted, directory)
    clips = [path for path in files if path.suffix == ".mp4"]
    if action == "recognize":
        return clips[:1], ""
    if action == "audio":
        audio = []
        for index, path in enumerate(clips):
            try:
                audio.append(await extract_audio(path, directory / f"audio-{index + 1}.mp3"))
            except MediaError:
                continue
        return audio, ""
    if not files and videos and action != "photos":
        raise MediaError("Видео из этого поста больше 50 МБ или Telegram не отдал его без входа.")
    return files, text if action in {"all", "media"} else ""


async def inspect(url, source):
    if source != "spotify":
        item = await ytdlp_metadata(url)
        title = item.get("title")
        if isinstance(title, str) and title:
            return f"{title[:250]}\nЧто прислать?"
    return "Что прислать?"


async def ytdlp_metadata(url, *, single_video=False):
    mode = ("--no-playlist", "--ignore-no-formats-error") if single_video else (
        "--flat-playlist", "--playlist-end", "1",
    )
    raw = await run(*ytdlp(), *mode, "--dump-single-json", "--", url, allow_failure=True)
    try:
        item = json.loads(raw)
    except ValueError:
        return {}
    return item if isinstance(item, dict) else {}


# Artist and title for the MP3 tags: catalog fields first, then "Artist - Song" from the
# video title, without channel suffixes and "(Official Video)"-style notes.
TAG_OPTIONS = (
    "--parse-metadata", "%(artist,creator,uploader|)s:%(meta_artist)s",
    "--parse-metadata", "%(track,title|)s:%(meta_title)s",
    "--parse-metadata", r"title:(?P<meta_artist>.+?)\s+[-–—]\s+(?P<meta_title>.+)",
    "--replace-in-metadata", "meta_artist", r"(?i)\s*(?:-\s*topic|vevo|official)$", "",
    "--replace-in-metadata", "meta_title",
    r"(?i)\s*[(\[][^)\]]*(?:official|video|audio|lyric|клип|премьера|visualizer)[^)\]]*[)\]]", "",
)


async def download_ytdlp(url, directory, audio=False, height=None, playlist=False,
                         timeout=240, explain_failure=False):
    options = [
        "--paths", str(directory), "-o", "%(playlist_index|0)s-%(id)s.%(ext)s",
        "--max-filesize", "49M", "--no-mtime",
    ]
    options += ["--yes-playlist", "--playlist-end", str(MAX_ITEMS)] if playlist else ["--no-playlist"]
    if audio:
        options += ["-f", "bestaudio[format_id!*=preview]/best[format_id!*=preview]",
                    "-x", "--audio-format", "mp3", "--audio-quality", "2",
                    # Telegram shows the ID3 title and artist; without them it shows the file name.
                    "-o", "%(playlist_index|0)s-%(artist,creator,uploader|Unknown).60B - %(track,title).90B.%(ext)s",
                    "--embed-metadata", *TAG_OPTIONS,
                    "--embed-thumbnail", "--convert-thumbnails", "jpg"]
    else:
        ceiling = height or 1080
        options += ["-f", f"bv*[height<={ceiling}]+ba/b[height<={ceiling}]/b[height<=?{ceiling}]",
                    "--merge-output-format", "mp4"]
    wanted = lambda: [path for path in ready_files(directory) if not audio or path.suffix.lower() == ".mp3"]
    try:
        await run(*ytdlp(), *options, "--", url, timeout=timeout, allow_failure=not explain_failure)
    except MediaError as error:
        if wanted():
            return wanted()
        if not is_youtube(url):
            raise
        logging.warning("YouTube download failed, retrying with other clients: %s: %s", url, error)
    if not wanted() and is_youtube(url):
        # YouTube sometimes refuses one player client; the TV and mobile web clients often still work.
        await run(*ytdlp(), "--extractor-args", "youtube:player_client=tv,web_safari,mweb", *options,
                  "--", url, timeout=timeout, allow_failure=not explain_failure)
    return wanted()


def is_youtube(url):
    host = (urlsplit(url).hostname or "").removeprefix("www.").removeprefix("m.")
    return host in {"youtube.com", "youtu.be", "music.youtube.com"}


def ready_files(directory):
    extensions = PICTURES | {".mp4", ".mkv", ".webm", ".mov", ".m4a", ".mp3"}
    return sorted(path for path in directory.rglob("*")
                  if path.is_file() and path.suffix.lower() in extensions
                  and 0 < path.stat().st_size <= MAX_UPLOAD)[:MAX_ITEMS]


async def audio_cover(path):
    """Square 320px JPEG from the MP3's embedded artwork, for Telegram's audio thumbnail."""
    target = path.with_name(path.stem + ".cover.jpeg")
    try:
        await run("ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(path), "-an",
                  "-frames:v", "1", "-vf",
                  "scale=320:320:force_original_aspect_ratio=increase,crop=320:320",
                  "-q:v", "4", str(target), timeout=20)
    except (MediaError, TimeoutError, OSError):
        return None
    return target if target.exists() and 0 < target.stat().st_size <= 200 * 1024 else None


async def extract_audio(path, target, seconds=None):
    limit = ["-t", str(seconds)] if seconds else []
    await run("ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(path),
              *limit, "-vn", "-codec:a", "libmp3lame", str(target), timeout=70)
    return target


async def download_yandex(url, directory, token):
    path = urlsplit(url).path
    track_match = re.fullmatch(r"/(?:album/(\d+)/)?track/(\d+)/?", path)
    album_match = re.fullmatch(r"/album/(\d+)/?", path)
    if not track_match and not album_match:
        raise MediaError("Пришлите ссылку Яндекс Музыки на трек или альбом.")

    client = ClientAsync(token, request=Request(timeout=15))
    try:
        if track_match:
            album_id, track_id = track_match.groups()
            key = f"{track_id}:{album_id}" if album_id else track_id
            tracks = await client.tracks(key)
        else:
            album = await client.albums_with_tracks(album_match[1])
            tracks = [track for volume in (album.volumes or []) for track in volume] if album else []

        files = []
        for index, track in enumerate(tracks[:MAX_ITEMS], start=1):
            if track.available is False:
                continue
            try:
                payload = await track.download_bytes_async(codec="mp3", bitrate_in_kbps=320)
            except InvalidBitrateError:
                try:
                    payload = await track.download_bytes_async(codec="mp3", bitrate_in_kbps=192)
                except InvalidBitrateError:
                    continue
            if payload and payload.startswith((b"ID3", b"\xff")) and len(payload) <= MAX_UPLOAD:
                name = re.sub(r"[^\w .-]", "_", track.title or str(track.id))[:95].strip(". ")
                target = directory / f"{index:02d} - {name or track.id}.mp3"
                target.write_bytes(payload)
                files.append(target)
    except UnauthorizedError as error:
        raise MediaError("Яндекс Музыка отклонила авторизацию. Администратору нужно переподключить аккаунт.") from error
    except YandexMusicError as error:
        raise MediaError("Яндекс Музыка не выдала аудиофайл для подключённого аккаунта на этом сервере.") from error
    if not files:
        raise MediaError("Яндекс Музыка не предоставила доступный MP3 для этой ссылки.")
    return files


async def fetch(url, source, directory, action):
    if source == "youtube" and action == "text":
        metadata = await ytdlp_metadata(url, single_video=True)
        if not metadata:
            raise MediaError("Не удалось открыть ролик YouTube и получить его описание.")
        description = metadata.get("description")
        if not isinstance(description, str) or not description.strip():
            raise MediaError("У этого ролика нет описания.")
        return [], description
    if source == "youtube" and action == "thumbnail":
        await run(*ytdlp(), "--no-playlist", "--ignore-no-formats-error", "--skip-download",
                  "--write-thumbnail", "--paths", str(directory), "-o", "thumbnail.%(ext)s",
                  "--", url, allow_failure=True)
        images = [path for path in ready_files(directory) if path.suffix.lower() in PICTURES]
        if not images:
            raise MediaError("Не удалось скачать обложку ролика YouTube.")
        return images, ""
    if source == "spotify":
        return await spotify_tracks(url, directory), ""
    if source == "yandex" and action == "thumbnail":
        return await download_yandex_cover(url, directory), ""
    if source == "yandex" and (token := os.getenv("YANDEX_MUSIC_TOKEN")):
        return await download_yandex(url, directory, token), ""
    if source == "telegram":
        return await fetch_telegram(url, directory, action)
    if source in GALLERIES:
        items, description = await gallery_info(url) if action in {"text", "all", "media"} else ([], "")
        if not description and (action == "text" or action in {"all", "media"} and source == "instagram"):
            description = (await ytdlp_metadata(url)).get("description") or ""
        if action == "text":
            if not description:
                raise MediaError("У этой публикации не удалось получить текст.")
            return [], description
        await run(sys.executable, "-m", "gallery_dl", "--ignore-config", "-D",
                  str(directory), "--range", f"1-{MAX_ITEMS}", "--", url,
                  timeout=180, allow_failure=True)
        files = ready_files(directory)
        if not any(path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"} for path in files) and (
            action in {"audio", "video", "recognize"} or not files
            or any(Path(urlsplit(item[1]).path).suffix.lower() in {".mp4", ".webm", ".mov"} for item in items)
        ):
            await download_ytdlp(url, directory)
            files = ready_files(directory)
        photos = [path for path in files if path.suffix.lower() in PICTURES]
        videos = [path for path in files if path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}]
        if action == "photos":
            return photos, ""
        if action == "video":
            return videos, ""
        if action == "media":
            return [path for path in files if path in photos or path in videos], description
        audio =[path for path in files if path.suffix.lower() in {".mp3", ".m4a"}]
        if action == "recognize":
            return (audio or videos)[:1], ""
        if action in {"audio", "all"}:
            for index, path in enumerate(videos):
                try:
                    audio.append(await extract_audio(path, directory / f"audio-{index + 1}.mp3"))
                except MediaError:
                    continue
        return (audio if action == "audio" else list(dict.fromkeys(files + audio))), description
    if source == "vk_music":
        return await vk_music(url, directory), ""
    if source == "lmusic":
        track = LMUSIC_TRACK.fullmatch(urlsplit(url).path)
        if not track:
            raise MediaError("Пришлите ссылку LMusic на отдельный трек.")
        return [await download_lmusic(track["id"], directory)], ""
    height = int(action) if action.isdecimal() else None
    files = await download_ytdlp(url, directory, audio=action == "audio" or source in MUSIC,
                                 height=height, playlist=source == "vk_wall" or source in MUSIC and is_collection(url, source),
                                 explain_failure=action == "audio" and source in {
                                     "soundcloud", "youtube", "bandcamp", "audius", "jamendo",
                                 })
    if source == "yandex" and not files:
        raise MediaError("Яндекс Музыка не отдала файл без авторизации. Администратору нужно подключить аккаунт Яндекса.")
    return files, ""


async def download_vk_audio(url, directory, token, user_agent=None):
    track = re.fullmatch(r"/audio(-?\d+_\d+)(?:_([a-zA-Z0-9]+))?/?", urlsplit(url).path)
    if not track:
        raise MediaError("Пришлите прямую ссылку VK на аудиозапись.")
    track_id, access_key = track.groups()
    audio_id = f"{track_id}_{access_key}" if access_key else track_id
    headers = {"User-Agent": user_agent} if user_agent else None
    try:
        async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.post(
                "https://api.vk.com/method/audio.getById",
                data={"v": "5.199", "audios": audio_id, "access_token": token},
                headers=headers,
                allow_redirects=False,
            ) as response:
                response.raise_for_status()
                result = await response.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as error:
        raise MediaError("Не удалось получить аудиозапись через API VK.") from error
    if not isinstance(result, dict):
        raise MediaError("VK вернул неожиданный ответ.")
    if isinstance(result.get("error"), dict):
        code = result["error"].get("error_code")
        code = code if isinstance(code, int) else "неизвестен"
        raise MediaError(f"VK не разрешил получить запись с этим доступом. Код VK: {code}.")
    tracks = result.get("response")
    if isinstance(tracks, dict):
        tracks = tracks.get("items")
    if not isinstance(tracks, list) or not tracks or not isinstance(tracks[0], dict):
        raise MediaError("VK не вернул аудиозапись.")
    item = tracks[0]
    _, separator, expected_id = track_id.partition("_")
    if not separator or str(item.get("id")) != expected_id:
        raise MediaError("VK вернул другую аудиозапись.")
    stream = item.get("url")
    parsed = urlsplit(stream) if isinstance(stream, str) else None
    cdn_domains = {"vkuseraudio.net", "vkuseraudio.ru", "vkuseraudio.com", "userapi.com", "okcdn.ru"}
    host = parsed.hostname if parsed else None
    if (not parsed or parsed.scheme != "https" or not host or parsed.username or parsed.password
            or not any(host == domain or host.endswith("." + domain) for domain in cdn_domains)):
        raise MediaError("VK не предоставил доступный полный аудиофайл.")
    try:
        files = await download_ytdlp(stream, directory, audio=True, timeout=60, explain_failure=True)
    except TimeoutError as error:
        raise MediaError("VK не успел отдать полный аудиофайл.") from error
    ffprobe = ("ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=noprint_wrappers=1:nokey=1")
    if not files or not isinstance(item.get("duration"), (int, float)):
        raise MediaError("Не удалось подтвердить, что VK отдал полный трек.")
    length = await run(*ffprobe, str(files[0]), timeout=10)
    try:
        actual = float(length)
    except ValueError:
        actual = 0
    if item["duration"] <= 0 or actual < item["duration"] - 2:
        raise MediaError("VK отдал только фрагмент записи.")
    return files


async def vk_music(url, directory):
    token = os.getenv("VK_AUDIO_TOKEN")
    if token and re.fullmatch(r"/audio-?\d+_\d+(?:_[a-zA-Z0-9]+)?/?", urlsplit(url).path):
        return await download_vk_audio(url, directory, token, os.getenv("VK_AUDIO_USER_AGENT"))
    return await download_ytdlp(url, directory, audio=True, playlist=True)


async def yandex_public_info(url):
    path = urlsplit(url).path
    if not re.fullmatch(r"/(?:album/\d+/)?track/\d+/?", path):
        return {}
    try:
        async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=7)) as session:
            async with session.post("https://ymload.ru/api/landing/preview",
                                    json={"url": f"https://music.yandex.ru{path}"}) as response:
                response.raise_for_status()
                data = await response.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("kind") == "track" else {}


async def download_yandex_cover(url, directory):
    metadata = await yandex_public_info(url)
    cover = metadata.get("cover")
    if not isinstance(cover, str):
        raise MediaError("Обложка этой записи недоступна.")
    parsed = urlsplit(cover)
    if parsed.scheme != "https" or parsed.netloc != "music-avatars.music.yandex.net":
        raise MediaError("Обложка этой записи недоступна.")
    try:
        async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.get(cover, allow_redirects=False) as response:
                extensions = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
                extension = extensions.get(response.content_type)
                if response.status != 200 or not extension:
                    raise MediaError("Яндекс не отдал обложку записи.")
                data = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    data.extend(chunk)
                    if len(data) > 5 * 1024 * 1024:
                        raise MediaError("Файл обложки слишком большой.")
    except (aiohttp.ClientError, TimeoutError) as error:
        raise MediaError("Не удалось загрузить обложку записи.") from error
    if not data or len(data) > 5 * 1024 * 1024:
        raise MediaError("Файл обложки недоступен.")
    path = directory / f"cover{extension}"
    path.write_bytes(data)
    return [path]


async def published_music_title(url, source):
    if source == "yandex":
        data = await yandex_public_info(url)
        title, artist = data.get("title"), data.get("artist")
        if isinstance(title, str) and title.strip() and isinstance(artist, str) and artist.strip():
            first_artist = artist.split(",", 1)[0].strip()
            return f"{first_artist} {title.strip()}"[:140]
        return None

    try:
        async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(url, allow_redirects=False) as response:
                if response.status != 200:
                    return None
                html = (await response.content.read(256 * 1024)).decode("utf-8", errors="replace")
    except (aiohttp.ClientError, TimeoutError):
        return None
    tags = re.findall(r"<meta\b[^>]+>", html, flags=re.IGNORECASE)
    title = ""
    for tag in tags:
        if re.search(r"""(?:name|property)=["']og:title["']""", tag, re.IGNORECASE):
            value = re.search(r"""content=(["'])(.*?)\1""", tag, re.IGNORECASE)
            if value:
                title = unescape(value.group(2)).strip()
                break
    if not title or re.search(r"вконтакте|вход|авторизация|vk музыка", title, re.IGNORECASE):
        return None
    return title[:140]


SEARCH_CACHE = {}
SEARCH_SOURCES = {
    "yandex": "Яндекс Музыка", "vk_music": "VK Музыка",
    "youtube": "YouTube", "soundcloud": "SoundCloud", "archive": "Internet Archive",
    "lmusic": "LMusic", "bandcamp": "Bandcamp", "audius": "Audius", "jamendo": "Jamendo",
}
PUBLISHER_TRACKS = (
    ("https://www.youtube.com/watch?v=oQIu3fg3-SM", "youtube",
     "Loose Cannon (feat. Frankie Palmeri)", "Gift Giver"),
)
LMUSIC_TRACK = re.compile(r"/mp3/[\w-]+/(?P<id>[0-9]{1,12})/?")
WEB_HEADERS = {"User-Agent": "Mozilla/5.0"}


def mp3_header(header):
    return header.startswith(b"ID3") or len(header) >= 2 and header[0] == 255 and header[1] & 224 == 224


async def download_lmusic(identifier, directory):
    url = f"https://lmusic.kz/api/download/{identifier}"
    path = directory / f"lmusic-{identifier}.mp3"
    try:
        async with aiohttp.ClientSession(trust_env=True, headers=WEB_HEADERS,
                                         timeout=aiohttp.ClientTimeout(total=70)) as session:
            async with session.get(url, allow_redirects=False) as response:
                if response.status != 200 or (response.content_length or 0) > MAX_UPLOAD:
                    raise MediaError("LMusic не выдал MP3 размером до 49 МБ.")
                header = await response.content.readexactly(3)
                if not mp3_header(header):
                    raise MediaError("LMusic не выдал аудиофайл.")
                size = len(header)
                with path.open("wb") as file:
                    file.write(header)
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        size += len(chunk)
                        if size > MAX_UPLOAD:
                            raise MediaError("MP3 превышает 49 МБ.")
                        file.write(chunk)
    except (aiohttp.ClientError, TimeoutError, asyncio.IncompleteReadError) as error:
        raise MediaError("Не удалось скачать MP3 с LMusic.") from error
    return path


async def lmusic_entry(session, url):
    track = LMUSIC_TRACK.fullmatch(urlsplit(url).path)
    async with session.get(url, allow_redirects=False) as response:
        if response.status != 200:
            return None
        page = await response.text(errors="replace")
    endpoint = f'/api/download/{track["id"]}'
    if f'href="{endpoint}"' not in page:
        return None
    scripts = re.findall(r'<script type="application/ld\+json">\s*(.*?)</script>', page, re.S)
    for script in scripts:
        try:
            recording = json.loads(script)
        except ValueError:
            continue
        if isinstance(recording, dict) and recording.get("@type") == "MusicRecording":
            break
    else:
        return None
    artists = recording.get("byArtist") or []
    if isinstance(artists, dict):
        artists = [artists]
    return {"title": recording.get("name"), "uploader": [artist["name"] for artist in artists
            if isinstance(artist, dict) and isinstance(artist.get("name"), str)], "url": url}


async def search_lmusic(query):
    async with aiohttp.ClientSession(trust_env=True, headers=WEB_HEADERS,
                                     timeout=aiohttp.ClientTimeout(total=5)) as session:
        async with session.get("https://lmusic.kz/search", params={"q": query}) as response:
            response.raise_for_status()
            page = await response.text(errors="replace")
        tracks = dict.fromkeys(re.findall(r'href="(/mp3/[\w-]+/[0-9]{1,12})"', page))
        entries = await asyncio.gather(*(lmusic_entry(session, "https://lmusic.kz" + path)
                                         for path in list(tracks)[:8]), return_exceptions=True)
    return [entry for entry in entries if isinstance(entry, dict)]


async def search_audius(query):
    async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=6)) as session:
        async with session.get("https://api.audius.co/v1/tracks/search",
                               params={"query": query, "limit": 12}) as response:
            response.raise_for_status()
            tracks = (await response.json()).get("data", [])
    entries = []
    for track in tracks:
        identifier = track.get("id")
        if (not isinstance(identifier, str) or not re.fullmatch(r"[a-zA-Z0-9]{1,32}", identifier)
                or not track.get("is_available") or not track.get("is_streamable")
                or track.get("stream_conditions")):
            continue
        entries.append({
            "title": track.get("title"), "uploader": (track.get("user") or {}).get("name"),
            "url": f"https://api.audius.co/v1/tracks/{identifier}/stream",
        })
    return entries


def public_music_page(link):
    try:
        url = urlsplit(link)
        if url.scheme != "https" or not url.hostname or url.port is not None or url.username is not None:
            return None
    except ValueError:
        return None
    host, path = url.hostname, url.path.rstrip("/")
    if host in {"youtube.com", "www.youtube.com", "music.youtube.com", "youtu.be"}:
        video_id = path.removeprefix("/") if host == "youtu.be" else parse_qs(url.query).get("v", [""])[0]
        if (host == "youtu.be" or path == "/watch") and re.fullmatch(r"[a-zA-Z0-9_-]{11}", video_id):
            return "youtube", f"https://www.youtube.com/watch?v={video_id}"
    if host in {"lmusic.kz", "www.lmusic.kz"} and LMUSIC_TRACK.fullmatch(path):
        return "lmusic", f"https://lmusic.kz{path}"
    if re.fullmatch(r"[a-z0-9-]+\.bandcamp\.com", host) and re.fullmatch(r"/track/[\w.-]+", path):
        return "bandcamp", f"https://{host}{path}"
    if host in {"jamendo.com", "www.jamendo.com"} and re.fullmatch(r"/track/[0-9]+(?:/[\w.-]+)?", path):
        return "jamendo", f"https://www.jamendo.com{path}"
    return None


async def search_music_web(query):
    async with aiohttp.ClientSession(trust_env=True, headers=WEB_HEADERS,
                                     timeout=aiohttp.ClientTimeout(total=6)) as session:
        async with session.get("https://lite.duckduckgo.com/lite/", params={"q": f"{query} mp3"}) as response:
            if response.status != 200:
                return []
            page = await response.text(errors="replace")
        candidates = {}
        for tag in re.findall(r"<a\s[^>]*['\"]result-link['\"][^>]*>", page, re.I):
            href = re.search(r'\bhref="([^"]+)"', tag, re.I)
            if not href:
                continue
            link = unescape(href[1])
            if link.startswith(("//duckduckgo.com/l/?", "https://duckduckgo.com/l/?")):
                link = parse_qs(urlsplit(link).query).get("uddg", [""])[0]
            if candidate := public_music_page(link):
                candidates[candidate] = None

        async def verify(source, url):
            if source == "lmusic":
                return await lmusic_entry(session, url)
            async with asyncio.timeout(7):
                info = await ytdlp_metadata(url, single_video=True)
            if info.get("extractor_key", "").casefold() != source or info.get("has_drm"):
                return None
            formats = info.get("formats") or []
            if not any(fmt.get("acodec") != "none" and "preview" not in str(fmt.get("format_id", "")).lower()
                       and not fmt.get("has_drm") for fmt in formats):
                return None
            return {"title": info.get("track") or info.get("title"), "artist": info.get("artist"), "url": url}

        selected = list(candidates)[:6]
        results = await asyncio.gather(*(verify(*candidate) for candidate in selected), return_exceptions=True)
    return [(source, entry) for (source, _), entry in zip(selected, results) if isinstance(entry, dict)]


SEARCH_TOKENS = {"yandex": "YANDEX_MUSIC_TOKEN", "vk_music": "VK_AUDIO_TOKEN"}


def active_search_sources():
    """Yandex and VK search need account tokens; the other catalogs are public."""
    return [source for source in SEARCH_SOURCES
            if source not in {"bandcamp", "jamendo"}
            and (source not in SEARCH_TOKENS or os.getenv(SEARCH_TOKENS[source]))]


async def search_vk(query):
    agent = os.getenv("VK_AUDIO_USER_AGENT", "").strip('"')
    async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=8)) as session:
        async with session.post(
            "https://api.vk.com/method/audio.search",
            data={"v": "5.199", "q": query, "count": "10", "access_token": os.getenv("VK_AUDIO_TOKEN")},
            headers={"User-Agent": agent} if agent else None,
        ) as response:
            response.raise_for_status()
            result = await response.json(content_type=None)
    items = (result.get("response") or {}).get("items") if isinstance(result, dict) else None
    if not isinstance(items, list):
        return None
    entries = []
    for item in items:
        if not isinstance(item, dict) or not item.get("url"):
            continue
        key = f"_{item['access_key']}" if item.get("access_key") else ""
        entries.append({
            "title": item.get("title") or "", "artist": item.get("artist") or "",
            "webpage_url": f"https://vk.com/audio{item.get('owner_id')}_{item.get('id')}{key}",
        })
    return entries


async def search_yandex(query):
    client = ClientAsync(os.getenv("YANDEX_MUSIC_TOKEN"), request=Request(timeout=10))
    found = await client.search(query, type_="track")
    tracks = found.tracks.results if found and found.tracks else []
    entries = []
    for track in tracks[:10]:
        if track.available is False or not track.albums:
            continue
        entries.append({
            "title": track.title or "",
            "artist": ", ".join(artist.name for artist in (track.artists or []) if artist.name),
            "webpage_url": f"https://music.yandex.ru/album/{track.albums[0].id}/track/{track.id}",
        })
    return entries


async def search_archive(query):
    escaped = query.replace("\\", "\\\\").replace('"', '\\"')
    expression = (
        f'mediatype:audio AND (title:"{escaped}" OR creator:"{escaped}") '
        'AND (licenseurl:creativecommons.org* OR licenseurl:"https://creativecommons.org"*)'
    )
    params = [("q", expression), ("output", "json"), ("rows", "4")]
    params += [("fl[]", field) for field in ("identifier", "title", "creator")]
    async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=7)) as session:
        async with session.get("https://archive.org/advancedsearch.php", params=params) as response:
            response.raise_for_status()
            docs = (await response.json(content_type=None)).get("response", {}).get("docs", [])

        async def original_audio(doc):
            identifier = doc.get("identifier")
            if not isinstance(identifier, str) or not re.fullmatch(r"[a-zA-Z0-9._-]+", identifier):
                return None
            try:
                async with session.get(f"https://archive.org/metadata/{identifier}") as response:
                    response.raise_for_status()
                    details = await response.json(content_type=None)
            except (aiohttp.ClientError, TimeoutError, ValueError):
                return None
            if str(details.get("metadata", {}).get("access-restricted-item", "")).lower() == "true":
                return None
            for file in details.get("files", []):
                name = file.get("name", "")
                if (isinstance(name, str) and name.lower().endswith(".mp3")
                        and str(file.get("private", "")).lower() != "true"):
                    return {"title": doc.get("title"), "uploader": doc.get("creator"),
                            "url": f"https://archive.org/download/{identifier}/{quote(name, safe='')}"}
            return None

        return [entry for entry in await asyncio.gather(*(original_audio(doc) for doc in docs)) if entry]


async def lookup_songs(source, query):
    if source == "archive":
        return await search_archive(query)
    if source == "yandex":
        return await search_yandex(query)
    if source == "vk_music":
        return await search_vk(query)
    if source == "lmusic":
        return await search_lmusic(query)
    if source == "audius":
        return await search_audius(query)
    engine = "ytsearch" if source == "youtube" else "scsearch"
    search_query = f"{query} песня music" if source == "youtube" else query
    raw = await run(*ytdlp(), "--flat-playlist", "--dump-single-json",
                    "--", f"{engine}8:{search_query}", timeout=13, allow_failure=True)
    catalog = json.loads(raw)
    return catalog.get("entries") if isinstance(catalog, dict) else None


def match_songs(source, entries, terms):
    if not isinstance(entries, list):
        return []
    minimum_overlap = len(terms) - (len(terms) > 4)
    versions = {"instrumental", "remix", "cover", "караоке", "инструментал"}
    matches = {}
    for position, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get("has_drm") is True:
            continue
        title = entry.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        artist = entry.get("artist") or entry.get("uploader") or entry.get("channel") or ""
        if isinstance(artist, list):
            artist = ", ".join(str(item) for item in artist)
        artist = str(artist)
        track = entry.get("webpage_url") or entry.get("url") or ""
        if source == "youtube" and re.fullmatch(r"[a-zA-Z0-9_-]{11}", str(track)):
            track = f"https://www.youtube.com/watch?v={track}"
        found = find_link(track) if isinstance(track, str) and track.startswith("https://") else None
        if not found or found[1] != source and source_for(track) != source:
            continue
        words = set(re.findall(r"[^\W_]+", f"{title} {artist}".casefold()))
        overlap = len(terms & words)
        if overlap < minimum_overlap or ("type beat" in title.casefold() and not {"type", "beat"} <= terms):
            continue
        priority = (overlap, not bool((words & versions) - terms), -position)
        matches.setdefault(track, (priority, (track, source, title.strip(), artist.strip())))
    return [item for _, item in sorted(matches.values(), key=lambda value: value[0], reverse=True)]


async def search_song_updates(query):
    normalized = " ".join(query.casefold().split())
    now = time.monotonic()
    cached = SEARCH_CACHE.get(normalized)
    if cached and cached[0] > now:
        yield cached[1]
        return

    main_query = " ".join(re.sub(r"\s*\((?:feat\.?|ft\.?|featuring)\s+[^)]*\)", " ", query,
                                 flags=re.I).split()) or query
    terms = set(re.findall(r"[^\W_]+", main_query.casefold()))
    if not terms:
        raise MediaError("Напишите название песни или имя исполнителя.")

    async def lookup(source):
        try:
            entries = await lookup_songs(source, main_query)
        except (aiohttp.ClientError, ValueError, TimeoutError, YandexMusicError):
            return False, []
        return isinstance(entries, list), match_songs(source, entries, terms)

    async def lookup_web():
        try:
            entries = await search_music_web(main_query)
        except (aiohttp.ClientError, ValueError, TimeoutError):
            return False, []
        grouped = {}
        for source, entry in entries:
            grouped.setdefault(source, []).append(entry)
        return True, [match for source, tracks in grouped.items() for match in match_songs(source, tracks, terms)[:3]]

    tasks = [asyncio.create_task(lookup(source)) for source in active_search_sources()]
    tasks.append(asyncio.create_task(lookup_web()))
    results = []
    seen = set()
    connected = False
    try:
        for track in PUBLISHER_TRACKS:
            url, _, title, artist = track
            words = set(re.findall(r"[^\W_]+", f"{title} {artist}".casefold()))
            if len(terms) >= 4 and terms <= words:
                results.append(track)
                seen.add(url)
        if results:
            yield list(results)
        for finished in asyncio.as_completed(tasks):
            ok, matches = await finished
            connected |= ok
            additions = [match for match in matches if match[0] not in seen][:4]
            if additions:
                seen.update(match[0] for match in additions)
                results.extend(additions)
                yield list(results)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    if not results:
        if not connected:
            raise MediaError("Сервисы поиска музыки сейчас недоступны. Попробуйте позже.")
        raise MediaError("Не нашёл совпадений. Попробуйте указать название и исполнителя.")
    if len(SEARCH_CACHE) >= 256:
        SEARCH_CACHE.pop(next(iter(SEARCH_CACHE)))
    SEARCH_CACHE[normalized] = (time.monotonic() + 300, results)


VERSION_WORDS = {"remix", "cover", "live", "karaoke", "караоке", "instrumental", "инструментал",
                 "минус", "slowed", "sped", "speed", "nightcore", "8d", "reverb", "bass", "boosted",
                 "acoustic", "кавер", "ремикс", "edit", "mashup", "type", "beat", "лайв",
                 "ringtone", "рингтон", "preview", "snippet", "teaser", "tutorial", "reaction", "8bit"}
SOURCE_BONUS = {"yandex": 0.3, "vk_music": 0.25, "youtube": 0.1, "soundcloud": 0.0, "archive": -0.3}


def match_score(query, title, artist, source):
    """Higher is closer to the requested recording: same words, no remix/cover tags."""
    wanted = set(re.findall(r"[^\W_]+", query.casefold()))
    words = set(re.findall(r"[^\W_]+", f"{title} {artist}".casefold()))
    if not wanted:
        return 0
    score = len(wanted & words) / len(wanted)
    score -= 0.35 * len((words & VERSION_WORDS) - wanted)
    score -= 0.02 * max(0, len(words - wanted) - 3)
    lowered = title.casefold()
    if source == "youtube":
        if "audio" in lowered or "- topic" in artist.casefold():
            score += 0.08
        if re.search(r"lyric|текст|sped|nightcore", f"{lowered} {artist.casefold()}"):
            score -= 0.12
        if re.search(r"\b(video|клип|lyric|текст)\b", lowered):
            score -= 0.05
    return score + SOURCE_BONUS.get(source, 0)


async def best_matches(query, limit=3):
    """The closest recordings for a title, best first."""
    tracks = await search_songs(query)
    ranked = sorted(tracks, key=lambda item: match_score(query, item[2], item[3], item[1]), reverse=True)
    return ranked[:limit]


def recording_key(title, artist):
    """Keep edition and guest credits while removing publishing labels."""
    title = re.sub(
        r"\s*[(\[]\s*(?:official(?: music)? (?:audio|video)|album track|lyric video|visualizer)\s*[)\]]",
        "", title, flags=re.I,
    )
    artist = re.split(r",\s*|\s+(?:feat(?:uring)?|ft)\.?\s+", artist, maxsplit=1, flags=re.I)[0]
    artist = re.sub(r"\s*(?:-\s*topic|vevo)$", "", artist, flags=re.I)
    track = title
    parts = re.split(r"\s+[-–—]\s+", title, maxsplit=1)
    if len(parts) == 2 and (not artist or parts[0].casefold() == artist.casefold()):
        artist, track = parts
    track = re.sub(r"\b(?:feat(?:uring)?|ft)\.?(?=\s)", "feat", track, flags=re.I)
    return tuple(" ".join(re.findall(r"[^\W_]+", part.casefold())) for part in (artist, track))


NOISE_WORDS = {"feat", "ft", "featuring", "official", "audio", "video", "lyric", "lyrics", "album", "track",
               "music", "hd", "hq", "4k", "remaster", "remastered", "version", "the", "a", "и", "песня"}


TRANSLIT = str.maketrans({"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
                          "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
                          "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts",
                          "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
                          "я": "ya"})


def song_words(text):
    """Words in one script, so Мияги and Miyagi compare equal."""
    words = set(re.findall(r"[^\W_]+", text.casefold())) - NOISE_WORDS
    return {word.translate(TRANSLIT) for word in words}


def same_song(title, artist, other_title, other_artist):
    """Loose match: every word of the core title, an artist word, and no remix or cover tags."""
    core = re.split(r"\s*[(\[]|\s+(?:feat|ft|featuring)\.?\s", title, maxsplit=1, flags=re.I)[0]
    wanted = song_words(core) or song_words(title)
    found = song_words(f"{other_title} {other_artist}")
    if not wanted or not wanted <= found:
        return False
    if artist:
        names = song_words(re.split(r",|&|\s+(?:feat|ft|x)\.?\s", artist, maxsplit=1, flags=re.I)[0])
        if names and not names & found:
            return False
    versions = {word.translate(TRANSLIT) for word in VERSION_WORDS}
    extra = (found & versions) - song_words(f"{title} {artist}")
    return not extra


@dataclass(frozen=True)
class RecognizedTrack:
    title: str
    artist: str = ""
    url: str = ""

    @property
    def name(self):
        return " — ".join(filter(None, (self.artist, self.title)))


async def fetch_recognized_track(track, directory):
    key = recording_key(track.title, track.artist)
    candidates = await best_matches(f"{track.artist} {track.title}".strip(), limit=32)
    exact = []
    for url, source, title, artist in candidates:
        candidate = recording_key(title, artist)
        if candidate == key or recording_key(title, "") == key or not key[0] and candidate[1] == key[1]:
            exact.append((url, source, track.title, track.artist))
    if not exact:
        raise MediaError("Не нашёл доступную копию распознанной записи.")
    return await fetch_song(exact[0], directory, exact[1:])


async def fetch_song(selected, directory, alternatives=()):
    """Try another publication of the chosen recording when its source fails."""
    url, source, title, artist = selected
    key = recording_key(title, artist)
    attempted = set()

    async def attempt(link, provider):
        attempted.add(link)
        folder = directory / f"source-{len(attempted)}"
        folder.mkdir()
        try:
            async with asyncio.timeout(90):
                files, _ = await fetch(link, provider, folder, "audio")
        except TimeoutError:
            logging.warning("Song source timed out: %s %s", provider, link)
            return None, "Источник слишком долго отвечает."
        except MediaError as error:
            logging.warning("Song source failed: %s %s: %s", provider, link, error)
            return None, str(error)
        path = next((file for file in files if file.suffix.lower() == ".mp3"), None)
        if not path:
            logging.warning("Song source gave no MP3: %s %s", provider, link)
        return path, "Источник не выдал полный MP3."

    async def try_alternatives(candidates):
        for link, provider, name, performer in candidates:
            if len(attempted) >= 6:
                break
            if link in attempted or not same_song(title, artist, name, performer):
                continue
            path, _ = await attempt(link, provider)
            if path:
                return path, link
        return None

    path, error = await attempt(url, source)
    if path:
        return path, url
    if key[1]:
        if result := await try_alternatives(alternatives):
            return result
        if len(attempted) < 6:
            try:
                candidates = await best_matches(" ".join(filter(None, key)), 12)
            except MediaError:
                candidates = []
            if result := await try_alternatives(candidates):
                return result
    raise MediaError(f"{SEARCH_SOURCES.get(source, source)}: {error} Доступную копию этой записи не нашёл.")


def is_collection(url, source):
    path = urlsplit(url).path
    if source == "spotify":
        return "/track/" not in path
    if source == "youtube":
        return path.rstrip("/") == "/playlist"
    if source == "soundcloud":
        return "/sets/" in path
    if source == "yandex":
        return "/track/" not in path
    if source == "vk_music":
        return "playlist" in url or "/album/" in path
    return source == "archive"


async def collection_items(url, source):
    """List a playlist or album as (kind, value, label): kind is "url" or "query"."""
    if source == "spotify":
        return [("query", title, title) for title in await spotify_titles(url)][:PLAYLIST_LIMIT]
    token = os.getenv("YANDEX_MUSIC_TOKEN")
    album = re.fullmatch(r"/album/(\d+)/?", urlsplit(url).path)
    if source == "yandex" and token and album:
        client = ClientAsync(token, request=Request(timeout=15))
        try:
            found = await client.albums_with_tracks(album[1])
        except YandexMusicError as error:
            raise MediaError("Яндекс Музыка не отдала список треков альбома.") from error
        tracks = [track for volume in (found.volumes or []) for track in volume] if found else []
        return [("url", f"https://music.yandex.ru/album/{album[1]}/track/{track.id}",
                 " ".join(filter(None, [", ".join(a.name for a in (track.artists or []) if a.name), track.title])))
                for track in tracks if track.available is not False][:PLAYLIST_LIMIT]
    raw = await run(*ytdlp(), "--flat-playlist", "--yes-playlist", "--playlist-end", str(PLAYLIST_LIMIT),
                    "--dump-single-json", "--", url, timeout=60, allow_failure=True)
    try:
        catalog = json.loads(raw)
    except ValueError:
        catalog = None
    if not isinstance(catalog, dict):
        raise MediaError("Не удалось открыть плейлист. Проверьте, что он доступен всем.")
    items = []
    for entry in catalog.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        link = entry.get("webpage_url") or entry.get("url") or ""
        if source == "youtube" and re.fullmatch(r"[a-zA-Z0-9_-]{11}", str(entry.get("id", ""))):
            link = f"https://www.youtube.com/watch?v={entry['id']}"
        if not isinstance(link, str) or not link.startswith("https://"):
            continue
        artist = entry.get("artist") or entry.get("uploader") or ""
        label = " ".join(filter(None, [str(artist) if source != "youtube" else "", entry.get("title") or ""]))
        items.append(("url", link, label.strip()))
    return items[:PLAYLIST_LIMIT]


async def collection_track(item, source, directory):
    """Download one playlist entry as MP3; fall back to the closest match by title."""
    kind, value, label = item
    if kind == "url":
        item_source = find_link(value)[1] if find_link(value) else source
        try:
            files, _ = await fetch(value, item_source, directory, "audio")
            mp3 = [path for path in files if path.suffix.lower() == ".mp3"]
            if mp3:
                return mp3[0]
        except (MediaError, TimeoutError):
            pass
    if not label:
        return None
    try:
        candidates = await best_matches(label, 2)
    except MediaError:
        return None
    for index, (link, link_source, _, _) in enumerate(candidates):
        folder = directory / f"alt-{index}"
        folder.mkdir(exist_ok=True)
        try:
            files, _ = await fetch(link, link_source, folder, "audio")
        except (MediaError, TimeoutError):
            continue
        mp3 = [path for path in files if path.suffix.lower() == ".mp3"]
        if mp3:
            return mp3[0]
    return None


async def search_songs(query):
    async for results in search_song_updates(query):
        pass
    return results


def find_track_list(node):
    if isinstance(node, dict):
        if isinstance(node.get("trackList"), list):
            return node["trackList"]
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            found = find_track_list(child)
            if found is not None:
                return found
    return None


async def spotify_embed(session, kind, identifier):
    async with session.get(f"https://open.spotify.com/embed/{kind}/{identifier}",
                           headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                                  "AppleWebKit/537.36 Chrome/131.0 Safari/537.36"}) as response:
        if response.status != 200:
            return {}
        html = await response.text(errors="replace")
    match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
    return json.loads(match[1]) if match else {}


async def spotify_track_info(session, url, identifier):
    try:
        payload = await spotify_embed(session, "track", identifier)
        entity = payload.get("props", {}).get("pageProps", {}).get("state", {}).get("data", {}).get("entity", {})
        title = entity.get("title") or entity.get("name")
        artists = entity.get("artists") or []
        if title and artists and artists[0].get("name"):
            return title, artists[0]["name"]
    except (aiohttp.ClientError, TimeoutError, ValueError):
        pass
    async with session.get("https://open.spotify.com/oembed", params={"url": url}) as response:
        item = await response.json(content_type=None) if response.status == 200 else {}
    return item.get("title") or "", ""


async def spotify_embed_titles(session, kind, identifier):
    """Read the public embed player for albums and playlists."""
    tracks = find_track_list(await spotify_embed(session, kind, identifier))
    titles = []
    for track in tracks or []:
        if isinstance(track, dict) and isinstance(track.get("title"), str) and track["title"].strip():
            artists = track.get("subtitle") if isinstance(track.get("subtitle"), str) else ""
            titles.append(f"{artists} {track['title']}".strip())
    return titles[:PLAYLIST_LIMIT]


async def spotify_api_titles(session, kind, identifier):
    client_id = os.getenv("SPOTIFY_CLIENT_ID")
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")
    if not client_id or not client_secret:
        return []
    async with session.post(
        "https://accounts.spotify.com/api/token",
        data={"grant_type": "client_credentials"}, auth=aiohttp.BasicAuth(client_id, client_secret),
    ) as response:
        if response.status != 200:
            return []
        token = (await response.json())["access_token"]
    segment = "albums" if kind == "album" else "playlists"
    resource = "tracks" if kind == "album" else "items"
    async with session.get(f"https://api.spotify.com/v1/{segment}/{identifier}/{resource}",
                           headers={"Authorization": f"Bearer {token}"},
                           params={"limit": 50}) as response:
        if response.status != 200:
            return []
        catalog = await response.json()
    titles = []
    for entry in catalog.get("items", []):
        track = entry if kind == "album" else entry.get("item") or entry.get("track")
        if track and track.get("name"):
            artists = ", ".join(artist["name"] for artist in track.get("artists", []))
            titles.append(f"{artists} {track['name']}".strip())
    return titles


def spotify_reference(url):
    path = urlsplit(url).path.strip("/").split("/")
    kind, identifier = path[-2:] if len(path) >= 2 else ("", "")
    if kind not in {"track", "album", "playlist"} or not re.fullmatch(r"[a-zA-Z0-9]{22}", identifier):
        raise MediaError("Пришлите ссылку Spotify на трек, альбом или плейлист.")
    return kind, identifier


async def spotify_titles(url):
    kind, identifier = spotify_reference(url)
    try:
        async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=20)) as session:
            if kind == "track":
                title, artist = await spotify_track_info(session, url, identifier)
                titles = [f"{artist} {title}".strip()] if title else []
            else:
                titles = await spotify_api_titles(session, kind, identifier)
                if not titles:
                    titles = await spotify_embed_titles(session, kind, identifier)
    except (aiohttp.ClientError, TimeoutError, ValueError, KeyError):
        raise MediaError("Spotify сейчас не отвечает. Попробуйте позже.") from None
    if not titles:
        raise MediaError("Spotify не отдал список треков. Проверьте, что плейлист открыт для всех.")
    return titles


async def spotify_tracks(url, directory):
    kind, identifier = spotify_reference(url)
    if kind == "track":
        try:
            async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=10)) as session:
                title, artist = await spotify_track_info(session, url, identifier)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise MediaError("Spotify сейчас не отдаёт данные трека.") from None
        if not title:
            raise MediaError("Spotify не выдал название трека.")
        name = f"{artist} {title}".strip()
        key = recording_key(title, artist)
        candidates = await best_matches(name, 20)
        matches = [entry for entry in candidates if same_song(title, artist, entry[2], entry[3])]
        if not matches:
            logging.warning("Spotify track without copies: %s — %s; candidates %s", artist, title,
                            [(entry[1], entry[2], entry[3]) for entry in candidates[:6]])
        if not matches:
            raise MediaError(f"Нашёл в Spotify «{title}». Доступную для скачивания копию этой записи не нашёл.")
        file, _ = await fetch_song(matches[0], directory, matches[1:])
        return [file]

    titles = await spotify_titles(url)
    files = []
    for index, title in enumerate(titles):
        folder = directory / str(index)
        try:
            files.extend(await download_ytdlp(f"ytsearch1:{title[:200]} official audio", folder, audio=True))
        except TimeoutError:
            if files:
                break
            raise
    return files


async def identify(sample, token, directory):
    clip = await extract_audio(sample, directory / "recognition.mp3", seconds=12)
    if not token:
        return await identify_with_shazam(clip)

    form = aiohttp.FormData()
    form.add_field("api_token", token)
    form.add_field("file", clip.read_bytes(), filename="sample.mp3", content_type="audio/mpeg")
    async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=25)) as session:
        async with session.post("https://api.audd.io/", data=form) as response:
            payload = await response.json(content_type=None)
    if payload.get("status") != "success":
        raise MediaError("Сервис распознавания временно недоступен.")
    track = payload.get("result")
    if not track or not track.get("title"):
        return None
    return RecognizedTrack(track["title"], track.get("artist") or "", track.get("song_link") or "")

async def identify_with_shazam(clip):
    proxy = None if proxy_bypass("amp.shazam.com") else getproxies().get("https")
    try:
        async with asyncio.timeout(25), Shazam() as client:
            result = await client.recognize(clip, proxy=proxy)
    except (aiohttp.ClientError, TimeoutError) as error:
        raise MediaError("Сервис распознавания временно недоступен. Попробуйте позже.") from error
    track = result.get("track")
    if not track or not track.get("title"):
        return None
    return RecognizedTrack(track["title"], track.get("subtitle") or "", track.get("url") or "")
