"""Playlists: storage, the Mini App HTTP API and audio streaming.

The bot keeps every track a user adds as a Telegram file_id. The Mini App
authenticates with Telegram initData, lists the playlist and plays tracks
through short-lived signed URLs. Audio is fetched from Telegram once and kept
in a local cache, so the player gets byte ranges (needed by iOS) and seeking.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import shutil
import time
import weakref
from pathlib import Path
from urllib.parse import parse_qsl, quote

import aiohttp
from aiohttp import web
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter

PAGE = Path(__file__).with_name("webapp") / "index.html"
CACHE_LIMIT = 3 * 1024 * 1024 * 1024
LINK_LIFETIME = 12 * 3600
TELEGRAM_DOWNLOAD_LIMIT = 20 * 1024 * 1024
AUDIO_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4"}


def init_playlists(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS tracks (
            id INTEGER PRIMARY KEY,
            file_unique_id TEXT NOT NULL UNIQUE,
            file_id TEXT NOT NULL,
            title TEXT NOT NULL,
            performer TEXT NOT NULL,
            duration INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS playlist (
            user_id INTEGER NOT NULL,
            track_id INTEGER NOT NULL,
            added_at INTEGER NOT NULL,
            PRIMARY KEY (user_id, track_id)
        );
        CREATE TABLE IF NOT EXISTS albums (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS albums_by_user ON albums (user_id);
        CREATE TABLE IF NOT EXISTS album_tracks (
            album_id INTEGER NOT NULL,
            track_id INTEGER NOT NULL,
            added_at INTEGER NOT NULL,
            PRIMARY KEY (album_id, track_id)
        );
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(tracks)")}
    if "thumb_file_id" not in columns:
        db.execute("ALTER TABLE tracks ADD COLUMN thumb_file_id TEXT")
    if "audio_suffix" not in columns:
        db.execute("ALTER TABLE tracks ADD COLUMN audio_suffix TEXT NOT NULL DEFAULT '.mp3'")
    if "shareable" not in columns:
        db.execute("ALTER TABLE tracks ADD COLUMN shareable INTEGER NOT NULL DEFAULT 1")


def playlist_audio_suffix(media):
    suffix = Path(media.file_name or "").suffix.lower()
    if suffix in AUDIO_TYPES:
        return suffix
    mime = (media.mime_type or "").lower()
    return {"audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a"}.get(mime)


def save_track(db, audio, *, shareable=True):
    """Store Telegram audio, including audio forwarded as a document."""
    title = getattr(audio, "title", None) or Path(audio.file_name or "Трек").stem
    performer = getattr(audio, "performer", None) or ""
    duration = getattr(audio, "duration", 0)
    thumb = getattr(audio, "thumbnail", None)
    suffix = playlist_audio_suffix(audio) or ".mp3"
    with db:
        db.execute("""
            INSERT INTO tracks (file_unique_id, file_id, title, performer, duration,
                                thumb_file_id, audio_suffix, shareable)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_unique_id) DO UPDATE SET file_id = excluded.file_id,
                thumb_file_id = COALESCE(excluded.thumb_file_id, tracks.thumb_file_id),
                audio_suffix = excluded.audio_suffix,
                shareable = MAX(tracks.shareable, excluded.shareable)
        """, (audio.file_unique_id, audio.file_id, title[:200], performer[:200], int(duration or 0),
              thumb.file_id if thumb else None, suffix, shareable))
    return db.execute("SELECT id FROM tracks WHERE file_unique_id = ?",
                      (audio.file_unique_id,)).fetchone()[0]


def track_by_file(db, file_id):
    row = db.execute("SELECT id FROM tracks WHERE file_id = ? AND shareable = 1", (file_id,)).fetchone()
    return row[0] if row else None


def add_to_playlist(db, user_id, track_id):
    with db:
        cursor = db.execute("INSERT OR IGNORE INTO playlist VALUES (?, ?, ?)",
                            (user_id, track_id, int(time.time())))
    return cursor.rowcount > 0


USER_COLLECTIONS = """
    SELECT 0 AS album_id, track_id, added_at FROM playlist WHERE user_id = ?
    UNION ALL
    SELECT album_tracks.album_id, track_id, added_at FROM album_tracks
    JOIN albums ON albums.id = album_tracks.album_id WHERE albums.user_id = ?
"""


async def json_object(request):
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest() from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest()
    return body


def valid_id(value, minimum=1):
    return type(value) is int and minimum <= value <= 2**63 - 1


def verify_init_data(init_data, token, max_age=7 * 86400):
    """Return the Telegram user id if initData is signed by this bot."""
    pairs = dict(parse_qsl(init_data or "", keep_blank_values=True))
    received = pairs.pop("hash", "")
    if not received or not received.isascii():
        return None
    check = "\n".join(f"{key}={value}" for key, value in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        if time.time() - int(pairs.get("auth_date", "0")) > max_age:
            return None
        return int(json.loads(pairs.get("user", "{}"))["id"])
    except (ValueError, KeyError, TypeError):
        return None


class PlaylistServer:
    def __init__(self, bot, token, db, data_dir):
        self.bot = bot
        self.token = token
        self.db = db
        self.cache = Path(data_dir) / "audio-cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.key = hmac.new(b"saveni-audio", token.encode(), hashlib.sha256).digest()
        self.locks = weakref.WeakValueDictionary()
        self.runner = None

    def sign(self, user_id, track_id, expires):
        message = f"{user_id}:{track_id}:{expires}".encode()
        return hmac.new(self.key, message, hashlib.sha256).hexdigest()[:40]

    def user(self, request):
        user_id = verify_init_data(request.headers.get("X-Init-Data"), self.token)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Откройте плейлист из бота.")
        return user_id

    async def page(self, request):
        return web.FileResponse(PAGE, headers={"Cache-Control": "no-cache"})

    async def playlist(self, request):
        user_id = self.user(request)
        albums = {album_id: {"id": album_id, "title": title, "track_ids": []}
                  for album_id, title in self.db.execute(
                      "SELECT id, title FROM albums WHERE user_id = ? ORDER BY id", (user_id,))}
        rows = self.db.execute(f"""
            WITH collections AS ({USER_COLLECTIONS})
            SELECT album_id, tracks.id, tracks.title, tracks.performer, tracks.duration, tracks.thumb_file_id,
                   tracks.audio_suffix
            FROM collections JOIN tracks ON tracks.id = collections.track_id
            ORDER BY album_id, collections.added_at, tracks.id
        """, (user_id, user_id))
        expires = int(time.time()) + LINK_LIFETIME
        main_tracks, album_tracks = {}, {}
        for album_id, track_id, title, performer, duration, thumb, suffix in rows:
            if album_id:
                albums[album_id]["track_ids"].append(track_id)
                if track_id in main_tracks or track_id in album_tracks:
                    continue
            query = f"{track_id}?u={user_id}&e={expires}&s={self.sign(user_id, track_id, expires)}"
            target = album_tracks if album_id else main_tracks
            target[track_id] = {
                "id": track_id, "title": title, "performer": performer, "duration": duration,
                "src": f"audio/{query}", "cover": f"cover/{query}" if thumb else None,
                "extension": suffix,
            }
        return web.json_response({"tracks": list(main_tracks.values()),
                                  "albums": list(albums.values()), "album_tracks": list(album_tracks.values())})

    def require_album(self, user_id, album_id):
        if not valid_id(album_id, minimum=0):
            raise web.HTTPBadRequest()
        if album_id and not self.db.execute("SELECT id FROM albums WHERE user_id = ? AND id = ?",
                                            (user_id, album_id)).fetchone():
            raise web.HTTPNotFound()

    def require_tracks(self, user_id, track_ids):
        if not isinstance(track_ids, list) or not track_ids or not all(valid_id(item) for item in track_ids):
            raise web.HTTPBadRequest()
        available = {track_id for track_id, in self.db.execute(
            f"SELECT track_id FROM ({USER_COLLECTIONS})", (user_id, user_id))}
        if not set(track_ids) <= available:
            raise web.HTTPNotFound()

    async def create_album(self, request):
        user_id = self.user(request)
        body = await json_object(request)
        title = body.get("title", "")
        if not isinstance(title, str) or len(title) > 64:
            raise web.HTTPBadRequest()
        title = " ".join(title.split()) or "Новый альбом"
        track_ids = [body["track_id"]] if "track_id" in body else []
        if track_ids:
            self.require_tracks(user_id, track_ids)
        with self.db:
            album_id = self.db.execute("INSERT INTO albums (user_id, title) VALUES (?, ?)", (user_id, title)).lastrowid
            if track_ids:
                self.db.execute("INSERT INTO album_tracks VALUES (?, ?, ?)", (album_id, track_ids[0], int(time.time())))
        return web.json_response({"id": album_id, "title": title, "track_ids": track_ids}, status=201)

    async def add_tracks(self, request):
        user_id = self.user(request)
        body = await json_object(request)
        album_id = body.get("album_id")
        self.require_album(user_id, album_id)
        track_ids = body.get("track_ids")
        self.require_tracks(user_id, track_ids)
        now = int(time.time())
        with self.db:
            if album_id:
                self.db.executemany("INSERT OR IGNORE INTO album_tracks VALUES (?, ?, ?)",
                                    ((album_id, track_id, now) for track_id in track_ids))
            else:
                self.db.executemany("INSERT OR IGNORE INTO playlist VALUES (?, ?, ?)",
                                    ((user_id, track_id, now) for track_id in track_ids))
        return web.json_response({"ok": True})

    async def remove(self, request):
        user_id = self.user(request)
        body = await json_object(request)
        album_id = body.get("album_id", 0)
        track_id = body.get("id")
        self.require_album(user_id, album_id)
        if not valid_id(track_id):
            raise web.HTTPBadRequest()
        with self.db:
            if album_id:
                self.db.execute("DELETE FROM album_tracks WHERE album_id = ? AND track_id = ?", (album_id, track_id))
            else:
                self.db.execute("DELETE FROM playlist WHERE user_id = ? AND track_id = ?", (user_id, track_id))
        return web.json_response({"ok": True})

    def check_link(self, request):
        try:
            track_id = int(request.match_info["track"])
            user_id = int(request.query["u"])
            expires = int(request.query["e"])
            signature = request.query["s"]
        except (KeyError, ValueError):
            raise web.HTTPForbidden() from None
        if (expires < time.time() or not signature.isascii()
                or not hmac.compare_digest(signature, self.sign(user_id, track_id, expires))):
            raise web.HTTPForbidden()
        return track_id

    async def cover(self, request):
        track_id = self.check_link(request)
        row = self.db.execute("SELECT thumb_file_id, file_unique_id FROM tracks WHERE id = ?",
                              (track_id,)).fetchone()
        if not row or not row[0]:
            raise web.HTTPNotFound()
        path = await self.cached(row[0], row[1], ".jpg")
        return web.FileResponse(path, headers={
            "Content-Type": "image/jpeg", "Cache-Control": "private, max-age=604800",
        })

    async def audio(self, request):
        track_id = self.check_link(request)
        row = self.db.execute("SELECT file_id, file_unique_id, audio_suffix, title, performer FROM tracks WHERE id = ?",
                              (track_id,)).fetchone()
        if not row:
            raise web.HTTPNotFound()
        path = await self.cached(*row[:3])
        headers = {
            "Content-Type": AUDIO_TYPES[row[2]], "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        }
        if request.query.get("download") == "1":
            name = " — ".join(filter(None, (row[4], row[3])))[:100].replace("/", "_").replace("\\", "_")
            filename = quote(name + row[2], safe="")
            headers["Content-Disposition"] = (
                f"""attachment; filename="track-{track_id}{row[2]}"; filename*=UTF-8''{filename}"""
            )
            headers["Access-Control-Allow-Origin"] = "https://web.telegram.org"
        return web.FileResponse(path, headers=headers)

    async def cache_upload(self, audio, source):
        """Seed the same bounded cache used for streaming before deleting a temporary upload."""
        path = self.cache / f"{audio.file_unique_id}{playlist_audio_suffix(audio) or '.mp3'}"
        lock = self.locks.setdefault(path.name, asyncio.Lock())
        async with lock:
            if path.exists() and path.stat().st_size == source.stat().st_size:
                os.utime(path)
                return
            partial = path.with_suffix(path.suffix + ".part")
            try:
                await asyncio.to_thread(shutil.copyfile, source, partial)
                partial.replace(path)
            finally:
                partial.unlink(missing_ok=True)
            self.trim()

    async def cached(self, file_id, unique_id, suffix=".mp3"):
        path = self.cache / f"{unique_id}{suffix}"
        lock = self.locks.setdefault(path.name, asyncio.Lock())
        async with lock:
            if path.exists() and path.stat().st_size:
                os.utime(path)
                return path
            partial = path.with_suffix(path.suffix + ".part")
            for attempt in range(2):
                try:
                    file = await self.bot.get_file(file_id)
                    if not file.file_path or (file.file_size or 0) > TELEGRAM_DOWNLOAD_LIMIT:
                        raise web.HTTPRequestEntityTooLarge(
                            max_size=TELEGRAM_DOWNLOAD_LIMIT, actual_size=file.file_size or 0,
                            text="Файл недоступен для плеера.")
                    await self.bot.download_file(file.file_path, destination=partial, timeout=90)
                    size = partial.stat().st_size
                    if not size or (file.file_size and size != file.file_size):
                        raise aiohttp.ClientPayloadError("Incomplete Telegram file")
                    partial.replace(path)
                    self.trim()
                    return path
                except (TelegramBadRequest, TelegramRetryAfter):
                    break
                except (TelegramAPIError, aiohttp.ClientError, TimeoutError):
                    if not attempt:
                        await asyncio.sleep(0.4)
                finally:
                    partial.unlink(missing_ok=True)
            raise web.HTTPBadGateway(text="Не удалось получить трек из Telegram.") from None

    def trim(self):
        files = sorted((item for item in self.cache.iterdir() if item.suffix in AUDIO_TYPES or item.suffix == ".jpg"),
                       key=lambda item: item.stat().st_mtime)
        total = sum(item.stat().st_size for item in files)
        for item in files:
            if total <= CACHE_LIMIT:
                break
            total -= item.stat().st_size
            item.unlink(missing_ok=True)

    async def start(self, port):
        app = web.Application()
        app.router.add_get("/", self.page)
        app.router.add_get("/api/playlist", self.playlist)
        app.router.add_post("/api/albums", self.create_album)
        app.router.add_post("/api/albums/tracks", self.add_tracks)
        app.router.add_post("/api/remove", self.remove)
        app.router.add_get("/audio/{track}", self.audio)
        app.router.add_get("/cover/{track}", self.cover)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", port).start()
        logging.getLogger("aiogram.dispatcher").info("Playlist app on 127.0.0.1:%s", port)

    async def stop(self):
        if self.runner:
            await self.runner.cleanup()
