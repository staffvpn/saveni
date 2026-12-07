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
import time
from pathlib import Path
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web
from aiogram.exceptions import TelegramAPIError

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


def verify_init_data(init_data, token, max_age=7 * 86400):
    """Return the Telegram user id if initData is signed by this bot."""
    pairs = dict(parse_qsl(init_data or "", keep_blank_values=True))
    received = pairs.pop("hash", "")
    if not received:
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
        self.locks = {}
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
        rows = self.db.execute("""
            SELECT tracks.id, tracks.title, tracks.performer, tracks.duration, tracks.thumb_file_id
            FROM playlist JOIN tracks ON tracks.id = playlist.track_id
            WHERE playlist.user_id = ? ORDER BY playlist.added_at, tracks.id
        """, (user_id,)).fetchall()
        expires = int(time.time()) + LINK_LIFETIME
        tracks = []
        for track_id, title, performer, duration, thumb in rows:
            query = f"{track_id}?u={user_id}&e={expires}&s={self.sign(user_id, track_id, expires)}"
            tracks.append({
                "id": track_id, "title": title, "performer": performer, "duration": duration,
                "src": f"audio/{query}", "cover": f"cover/{query}" if thumb else None,
            })
        return web.json_response({"tracks": tracks})

    async def remove(self, request):
        user_id = self.user(request)
        try:
            track_id = int((await request.json())["id"])
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest() from None
        with self.db:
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
        if expires < time.time() or not hmac.compare_digest(signature, self.sign(user_id, track_id, expires)):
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
        row = self.db.execute("SELECT file_id, file_unique_id, audio_suffix FROM tracks WHERE id = ?",
                              (track_id,)).fetchone()
        if not row:
            raise web.HTTPNotFound()
        path = await self.cached(*row)
        return web.FileResponse(path, headers={
            "Content-Type": AUDIO_TYPES[row[2]], "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        })

    async def cached(self, file_id, unique_id, suffix=".mp3"):
        path = self.cache / f"{unique_id}{suffix}"
        if path.exists():
            os.utime(path)
            return path
        lock = self.locks.setdefault(path.name, asyncio.Lock())
        async with lock:
            if path.exists():
                return path
            try:
                file = await self.bot.get_file(file_id)
            except TelegramAPIError:
                raise web.HTTPRequestEntityTooLarge(
                    max_size=TELEGRAM_DOWNLOAD_LIMIT, actual_size=0,
                    text="Telegram не отдаёт этот файл боту.") from None
            url = f"https://api.telegram.org/file/bot{self.token}/{file.file_path}"
            partial = path.with_suffix(path.suffix + ".part")
            try:
                async with aiohttp.ClientSession(trust_env=True,
                                                 timeout=aiohttp.ClientTimeout(total=120)) as session:
                    async with session.get(url) as response:
                        response.raise_for_status()
                        with partial.open("wb") as handle:
                            async for chunk in response.content.iter_chunked(256 * 1024):
                                handle.write(chunk)
            except (aiohttp.ClientError, TimeoutError):
                partial.unlink(missing_ok=True)
                raise web.HTTPBadGateway(text="Не удалось получить трек из Telegram.") from None
            partial.replace(path)
        self.locks.pop(path.name, None)
        self.trim()
        return path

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
