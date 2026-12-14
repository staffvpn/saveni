import asyncio
import logging
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from hashlib import sha1
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp
from yarl import URL

from aiogram.client.session.aiohttp import AiohttpSession
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    ChatMemberUpdated, ChosenInlineResult, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
    InlineQuery, InlineQueryResultArticle, InlineQueryResultCachedAudio, InlineQueryResultsButton,
    InputMediaAudio, InputMediaPhoto, InputMediaVideo, InputTextMessageContent, KeyboardButton,
    BotCommand, MenuButtonWebApp, ReplyKeyboardMarkup, WebAppInfo,
)

from webapp import (
    PlaylistServer, TELEGRAM_DOWNLOAD_LIMIT, add_to_playlist, init_playlists, playlist_audio_suffix,
    save_track, track_by_file,
)
from media import (
    extract_audio, RecognizedTrack, RecordingUnavailable, RecognitionUnavailable, audio_cover,
    GALLERIES, MAX_UPLOAD, MUSIC, PICTURES, MediaError, fetch,
    alternate_query, best_matches, match_score, collection_items, collection_track, is_collection, find_link, identify,
    inspect, inspect_gallery, inspect_telegram, instagram_permalink, identify_post, fetch_music_link,
    fit_playlist, has_extra_edition,
    fetch_recognized_track, fetch_song, search_song_updates, SEARCH_SOURCES, spotify_recording, spotify_reference,
)

router = Router()
admin_ids = {int(value) for value in os.getenv("ADMIN_IDS", "").replace(",", " ").split()}
audd_token = os.getenv("AUDD_TOKEN")
webapp_url = os.getenv("WEBAPP_URL", "").strip()
slots = asyncio.Semaphore(3)
active = set()
offers = {}
admin_input = {}
inline_offers = {}
collections = {}
bot_username = "savenibot"
db = None
server = None

HELP = "Как пользоваться"
PLAYLIST = "Мой плейлист"
ADMIN = "Админка"
ADD_GROUP = "Добавить бота в группу"
SIGNATURE = "Скачано через @savenibot\nhttps://t.me/savenibot"
PHOTO_LIMIT = 10 * 1024 * 1024
ALBUM_PHOTOS = {".jpg", ".jpeg", ".png"}


def set_signature(username):
    global SIGNATURE, bot_username
    bot_username = username
    SIGNATURE = f"Скачано через @{username}\nhttps://t.me/{username}"

MENU = {
    "video": [("Видео 360p", "360"), ("Видео 720p", "720"), ("Видео 1080p", "1080"), ("Звук MP3", "audio")],
    "music": [("Прислать MP3", "audio")],
    "vk_wall": [("Видео", "video"), ("Музыка MP3", "audio")],
}


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def playlist_markup(track_id=None, *, forwarded=False):
    data = f"pl:{track_id}" if track_id else "pl"
    if forwarded:
        data = "pl:forwarded"
    return keyboard([[InlineKeyboardButton(text="В плейлист", callback_data=data)]])


def main_keyboard(user_id):
    buttons = [KeyboardButton(text=HELP)]
    if user_id in admin_ids:
        buttons.append(KeyboardButton(text=ADMIN))
    rows = [buttons, [KeyboardButton(text=ADD_GROUP)]]
    if webapp_url:
        rows.insert(0, [KeyboardButton(text=PLAYLIST, web_app=WebAppInfo(url=webapp_url))])
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True, is_persistent=True,
    )


def admin_keyboard(rows):
    return keyboard([
        [InlineKeyboardButton(text=label, callback_data=f"manage:{action}") for label, action in row]
        for row in rows
    ])



def register_offer(message, user_id, actions):
    now = time.monotonic()
    for key in [key for key, item in offers.items() if item[0] < now]:
        offers.pop(key, None)
    if len(offers) >= 500:
        offers.pop(next(iter(offers)))
    code = secrets.token_hex(8)
    offers[code] = (now + 1800, user_id, message.chat.id, actions)
    return code


def channels():
    return db.execute("SELECT id, title, url FROM channels ORDER BY title").fetchall()


def setting(key, default=None):
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(key, value):
    with db:
        if value is None:
            db.execute("DELETE FROM settings WHERE key = ?", (key,))
        else:
            db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, str(value)))


def required_count(total):
    """How many of the listed channels a user must follow; None in settings means all."""
    value = setting("required")
    if value is None or not value.isdigit():
        return total
    return min(int(value), total)


def required_label(total):
    need = required_count(total)
    if not total or need == 0:
        return "подписка не нужна, бот открыт для всех"
    if need == total:
        return f"на все каналы ({total})"
    return f"на любые {need} из {total}"


def is_member(member):
    return member.status not in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED} and (
        member.status != ChatMemberStatus.RESTRICTED or member.is_member
    )



def init_statistics(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS user_activity (
            user_id INTEGER PRIMARY KEY,
            last_seen INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS group_activity (
            chat_id INTEGER PRIMARY KEY
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS bot_chats (
            chat_id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            username TEXT,
            active INTEGER NOT NULL,
            observed INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS file_counter (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            sent INTEGER NOT NULL DEFAULT 0
        );
        INSERT OR IGNORE INTO file_counter (id) VALUES (1);
        CREATE TABLE IF NOT EXISTS daily_requests (
            day TEXT NOT NULL,
            source TEXT NOT NULL,
            success INTEGER NOT NULL,
            count INTEGER NOT NULL,
            PRIMARY KEY (day, source, success)
        );
    """)


def record_activity(chat, user_id):
    with db:
        db.execute("""
            INSERT INTO user_activity VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET last_seen = MAX(last_seen, excluded.last_seen)
        """, (user_id, int(time.time())))
    if chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
        save_chat(chat, True, int(time.time()))


def save_chat(chat, present, observed):
    with db:
        db.execute("""
            INSERT INTO bot_chats VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title,
                username = excluded.username, active = excluded.active, observed = excluded.observed
            WHERE bot_chats.observed <= excluded.observed
        """, (chat.id, chat.title or str(chat.id), chat.username, present, observed))


async def recover_known_groups(bot):
    legacy = db.execute("""
        SELECT chat_id FROM group_activity
        WHERE chat_id NOT IN (SELECT chat_id FROM bot_chats)
    """).fetchall()
    for chat_id, in legacy:
        observed = int(time.time())
        try:
            member = await bot.get_chat_member(chat_id, bot.id, request_timeout=5)
            chat = await bot.get_chat(chat_id, request_timeout=5)
        except TelegramAPIError:
            continue
        save_chat(chat, is_member(member), observed)


def record_request(source, success):
    with db:
        db.execute("""
            INSERT INTO daily_requests VALUES (date('now'), ?, ?, 1)
            ON CONFLICT(day, source, success) DO UPDATE SET count = count + 1
        """, (source, success))


async def show_statistics(message, bot, page=0):
    if page == 0:
        await recover_known_groups(bot)
    users, = db.execute("SELECT COUNT(*) FROM user_activity").fetchone()
    sent, = db.execute("SELECT sent FROM file_counter WHERE id = 1").fetchone()
    chats = db.execute("""
        SELECT chat_id, title, username FROM bot_chats WHERE active ORDER BY title COLLATE NOCASE, chat_id
    """).fetchall()

    page_size = 10
    last_page = max(0, (len(chats) - 1) // page_size)
    page = min(page, last_page)
    lines = ["Статистика СЕЙВНИ", "",
             f"👤 Пользователи — {users}", f"📥 Отправлено файлов — {sent}",
             f"💬 Чаты с ботом — {len(chats)}"]
    if chats:
        lines.append("")
        for chat_id, title, username in chats[page * page_size:(page + 1) * page_size]:
            label = f"@{username}" if username else str(chat_id)
            title = " ".join(title.split())[:100]
            lines.append(f"• {title} ({label})")
    rows = []
    if last_page:
        navigation = []
        if page:
            navigation.append(("← Назад", f"stats:{page - 1}"))
        if page < last_page:
            navigation.append(("Дальше →", f"stats:{page + 1}"))
        rows.append(navigation)
    rows.append([("Обновить", "stats"), ("В админку", "home")])
    await message.answer("\n".join(lines), reply_markup=admin_keyboard(rows))


async def subscription_state(bot, user_id):
    """Return (allowed, need, subscribed, missing buttons, check failed)."""
    if user_id in admin_ids:
        return True, 0, 0, [], False
    required_channels = channels()
    need = required_count(len(required_channels))
    if need == 0:
        return True, 0, 0, [], False
    missing = []
    subscribed = 0
    failed = False
    for channel_id, title, url in required_channels:
        try:
            member = await bot.get_chat_member(channel_id, user_id)
        except TelegramAPIError:
            failed = True
            missing.append([InlineKeyboardButton(text=title, url=url)])
            continue
        if is_member(member):
            subscribed += 1
            if subscribed >= need:
                return True, need, subscribed, [], False
        else:
            missing.append([InlineKeyboardButton(text=title, url=url)])
    return False, need, subscribed, missing, failed and subscribed + len(missing) == 0


async def authorize(message, bot, user_id, notify=True):
    record_activity(message.chat, user_id)
    allowed, need, subscribed, missing, failed = await subscription_state(bot, user_id)
    if allowed or not notify:
        return allowed
    if failed:
        await message.reply("Сейчас не удаётся проверить подписку. Попробуйте позже.")
        return False
    if need == len(channels()):
        text = "Подпишитесь на каналы, чтобы пользоваться ботом."
    else:
        text = f"Чтобы пользоваться ботом, подпишитесь ещё на {need - subscribed} из этих каналов."
    missing.append([InlineKeyboardButton(text="Проверить подписку", callback_data="subscription")])
    await message.reply(text, reply_markup=keyboard(missing))
    return False


def album_ready(path):
    suffix = path.suffix.lower()
    return suffix == ".mp4" or suffix in ALBUM_PHOTOS and path.stat().st_size <= PHOTO_LIMIT


def count_files(amount):
    with db:
        db.execute("UPDATE file_counter SET sent = sent + ? WHERE id = 1", (amount,))


async def cache_upload(audio, path):
    if server:
        try:
            await server.cache_upload(audio, path)
        except OSError:
            logging.warning("Could not cache audio locally, using Telegram on first play")


async def send_file(message, path, *, track=None):
    if path.stat().st_size > MAX_UPLOAD:
        raise MediaError("Этот файл больше 49 МБ.")
    upload = FSInputFile(path)
    suffix = path.suffix.lower()
    try:
        if suffix == ".mp3":
            cover = await audio_cover(path)
            playable = await fit_playlist(path, TELEGRAM_DOWNLOAD_LIMIT)
            sent = await message.reply_audio(
                FSInputFile(playable or path), caption=SIGNATURE,
                title=track.title[:64] if track else None, performer=track.artist[:64] if track else None,
                reply_markup=playlist_markup() if playable else None,
                thumbnail=FSInputFile(cover) if cover else None,
            )
            if playable and sent.audio:
                save_track(db, sent.audio)
                await cache_upload(sent.audio, playable)
            count_files(1)
            return sent
        elif suffix == ".mp4":
            await message.reply_video(upload, caption=SIGNATURE, supports_streaming=True)
        elif suffix in ALBUM_PHOTOS and path.stat().st_size <= PHOTO_LIMIT:
            await message.reply_photo(upload, caption=SIGNATURE)
        else:
            await message.reply_document(upload, caption=SIGNATURE)
    except TelegramAPIError:
        if suffix in ALBUM_PHOTOS:
            await message.reply_document(FSInputFile(path), caption=SIGNATURE)
        else:
            raise
    count_files(1)


async def send_files(message, files):
    """Carousels go out as Telegram albums of up to 10 items, the rest one by one."""
    visual = [path for path in files if album_ready(path)]
    rest = [path for path in files if path not in visual]
    for start in range(0, len(visual), 10):
        chunk = visual[start:start + 10]
        if len(chunk) == 1:
            await send_file(message, chunk[0])
            continue
        media = []
        for index, path in enumerate(chunk):
            caption = SIGNATURE if index == 0 else None
            if path.suffix.lower() == ".mp4":
                media.append(InputMediaVideo(media=FSInputFile(path), caption=caption,
                                             supports_streaming=True))
            else:
                media.append(InputMediaPhoto(media=FSInputFile(path), caption=caption))
        try:
            await message.reply_media_group(media)
        except TelegramAPIError:
            for path in chunk:
                await send_file(message, path)
        else:
            count_files(len(chunk))
    for path in rest:
        await send_file(message, path)


def recognition_key(track):
    return f"recognized:{track.url or track.name.casefold()}"


def catalog_name(text):
    """Preserve word order, edition and guest names across catalogs."""
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"\b(?:ft|featuring)\b", "feat", text)
    return " ".join(re.findall(r"[^\W_]+", text))


def catalog_key(artist, title):
    return f"recording:{catalog_name(artist)}|{catalog_name(title)}"


def cached_recording(track):
    """An earlier catalog download may already have the requested full audio."""
    key = recognition_key(track)
    if (file_id := cached_audio(key)) and track_by_file(db, file_id):
        return file_id
    if not track.artist:
        return None
    alias = catalog_key(track.artist, track.title)
    if (file_id := cached_audio(alias)) and track_by_file(db, file_id):
        remember_audio(file_id, key)
        return file_id
    row = db.execute("""
        SELECT t.file_id FROM tracks AS t JOIN audio_cache AS c ON c.file_id = t.file_id
        WHERE t.shareable = 1 AND t.duration > 31 AND c.url LIKE 'https://%'
          AND t.title = ? COLLATE NOCASE AND t.performer = ? COLLATE NOCASE
        ORDER BY t.id DESC LIMIT 1
    """, (track.title, track.artist)).fetchone()
    if row:
        remember_audio(row[0], key)
        return row[0]
    return None


def recognition_buttons(message, user_id, track, *, original=None, track_id=None):
    actions = {"recognized_mp3": (track, original), "recognized_save": (track, original)}
    code = register_offer(message, user_id, actions)
    buttons = [InlineKeyboardButton(text="Скачать MP3", callback_data=f"media:{code}:recognized_mp3")]
    if track_id is None:
        buttons.append(InlineKeyboardButton(text="В плейлист", callback_data=f"media:{code}:recognized_save"))
    elif webapp_url and message.chat.type == ChatType.PRIVATE:
        target = str(URL(webapp_url).update_query(track=track_id))
        buttons.append(InlineKeyboardButton(text="Слушать", web_app=WebAppInfo(url=target)))
    return keyboard([buttons])


async def offer_original(message, user_id, original, track=None, *, reason=None):
    """Never silently substitute a clip for a full song."""
    source = "ролика" if original[0] != "upload" else "файла"
    label = reason or (f"{track.name}\nПолная версия сейчас недоступна." if track
                       else "Не разобрал название. Попробуйте прислать отрывок с более чистым звуком.")
    await message.reply(
        f"{label}\n\nЭти кнопки сохранят только звук из вашего {source}.",
        reply_markup=recognition_buttons(message, user_id, None, original=original),
    )


async def send_track_result(message, user_id, track, original):
    if not track:
        await offer_original(message, user_id, original)
        return False
    text = "\n".join(filter(None, (track.name, track.url)))
    markup = recognition_buttons(message, user_id, track, original=original)
    await message.reply(text, reply_markup=markup)
    return True


async def original_audio(bot, original, directory):
    source, value = original
    if source == "upload":
        sample = directory / "sample"
        await bot.download(value, destination=sample)
        samples = [sample]
    else:
        samples, _ = await fetch(value, source, directory, "recognize")
    for index, sample in enumerate(samples):
        try:
            return await extract_audio(sample, directory / f"clip-{index}.mp3")
        except MediaError:
            continue
    raise MediaError("Нет звуковой дорожки. Пришлите видео со звуком.")


async def perform(message, user_id, job, source=None):
    activity = (user_id, source == "search")
    if activity in active or len(active) >= 12:
        await message.reply("Уже есть активная задача или очередь заполнена. Попробуйте чуть позже.")
        return
    active.add(activity)
    success = False
    try:
        async with slots, asyncio.timeout(420):
            with TemporaryDirectory(prefix="saveni-") as directory:
                success = await job(Path(directory)) is not False
    except MediaError as error:
        await message.reply(str(error))
    except TimeoutError:
        await message.reply("Источник слишком долго отвечает. Попробуйте позже.")
    except Exception as error:
        logging.warning("Media task failed: %s", type(error).__name__)
        await message.reply("Не удалось обработать запрос. Попробуйте другую ссылку или файл.")
    finally:
        active.discard(activity)
        if source is not None:
            record_request(source, success)


async def show_song_choices(message, user_id, text, prompt="Выберите запись для скачивания в MP3."):
    actions = {}
    code = register_offer(message, user_id, actions)
    menu_message = None
    async for tracks in search_song_updates(text):
        buttons = []
        for i, (url, source, title, artist) in enumerate(tracks):
            key = f"song{i}"
            actions[key] = (url, source, title, artist)
            name = f"{title} · {artist}" if artist and artist.casefold() not in title.casefold() else title
            buttons.append([InlineKeyboardButton(
                text=f"{name[:64]} · {SEARCH_SOURCES[source]}", callback_data=f"media:{code}:{key}",
            )])
        markup = keyboard(buttons)
        if menu_message:
            await menu_message.edit_reply_markup(reply_markup=markup)
        else:
            menu_message = await message.reply(prompt, reply_markup=markup)


def song_label(title, artist, source):
    name = f"{title} · {artist}" if artist and artist.casefold() not in title.casefold() else title
    return f"{name[:60]} · {SEARCH_SOURCES.get(source, source)}"


async def search_and_send(message, user_id, text, directory):
    """A song name gets the single closest recording; other versions wait behind a button."""
    key = "query:" + " ".join(text.casefold().split())

    async def cached_result():
        for lookup in dict.fromkeys([key, "catalog:" + catalog_name(alternate_query(text) or text)]):
            if await send_cached(message, lookup, playlist_markup()):
                return True
        return False

    try:
        ranked = await best_matches(text, limit=9)
    except MediaError:
        if await cached_result():
            return
        raise
    actions = {f"song{index}": entry for index, entry in enumerate(ranked)}
    actions["versions"] = text
    code = register_offer(message, user_id, actions)
    if has_extra_edition(text, ranked[0]):
        if await cached_result():
            return
        await show_versions(message, code, actions, include_first=True)
        return
    rows = playlist_markup().inline_keyboard
    if len(ranked) > 1:
        rows = rows + [[InlineKeyboardButton(text="Другие версии", callback_data=f"media:{code}:versions")]]
    url = ranked[0][0]
    if file_id := await send_cached(message, url, keyboard(rows)):
        remember_audio(file_id, key)
        return
    try:
        path, actual_url = await fetch_song(ranked[0], directory, ranked[1:])
    except MediaError:
        if await cached_result():
            return
        if len(ranked) == 1:
            raise
        await show_versions(message, code, actions)
        return False
    sent = await send_file(message, path)
    if not sent or not sent.audio:
        raise MediaError("Не удалось отправить MP3 в Telegram.")
    if not track_by_file(db, sent.audio.file_id):
        return
    remember_audio(sent.audio.file_id, url, actual_url, key)
    try:
        await sent.edit_reply_markup(reply_markup=keyboard(rows))
    except TelegramAPIError:
        pass


async def show_versions(message, code, actions, *, include_first=False):
    buttons = [[InlineKeyboardButton(text=song_label(entry[2], entry[3], entry[1]),
                                     callback_data=f"media:{code}:{key}")]
               for key, entry in actions.items() if key.startswith("song") and (include_first or key != "song0")]
    await message.reply("Выберите версию песни.", reply_markup=keyboard(buttons))


async def deliver_song(message, user_id, selected, alternatives):
    url, source, _, _ = selected

    async def job(directory):
        if await send_cached(message, url, playlist_markup()):
            return
        path, actual_url = await fetch_song(selected, directory, alternatives)
        sent = await send_file(message, path)
        if not sent or not sent.audio:
            raise MediaError("Не удалось отправить MP3 в Telegram.")
        if track_by_file(db, sent.audio.file_id):
            remember_audio(sent.audio.file_id, url, actual_url)

    await perform(message, user_id, job, "vk" if source.startswith("vk") else source)


async def save_recognized(bot, user_id, track, directory, *, clip=None):
    key = recognition_key(track) if clip is None else None
    file_id = cached_recording(track) if key else None
    track_id = track_by_file(db, file_id) if file_id else None
    if not track_id:
        if clip is None:
            path, actual_url = await fetch_recognized_track(track, directory)
        else:
            path = clip
        playable = await fit_playlist(path, TELEGRAM_DOWNLOAD_LIMIT)
        if not playable:
            raise MediaError("Запись слишком длинная для плеера. Её можно скачать кнопкой «Скачать MP3».")
        cover = await audio_cover(path)
        try:
            sent = await bot.send_audio(
                user_id, FSInputFile(playable), title=track.title[:64], performer=track.artist[:64] or None,
                thumbnail=FSInputFile(cover) if cover else None, disable_notification=True,
            )
        except TelegramForbiddenError:
            raise MediaError(f"Откройте @{bot_username} в личном чате и нажмите «Старт».") from None
        try:
            if not sent.audio:
                raise MediaError("Telegram не принял запись как аудио. Попробуйте другую ссылку.")
            track_id = save_track(db, sent.audio, shareable=clip is None)
            if key:
                remember_audio(sent.audio.file_id, key, actual_url)
            await cache_upload(sent.audio, playable)
        finally:
            try:
                await bot.delete_message(user_id, sent.message_id)
            except TelegramAPIError:
                pass
    added = add_to_playlist(db, user_id, track_id)
    return track_id, "Добавлено в «Мой плейлист»." if added else "Этот трек уже в плейлисте."


async def send_recording(message, track, directory):
    key = recognition_key(track)
    if cached_recording(track) and await send_cached(message, key, playlist_markup()):
        return
    path, actual_url = await fetch_recognized_track(track, directory)
    sent = await send_file(message, path, track=track)
    if sent and sent.audio and track_by_file(db, sent.audio.file_id):
        remember_audio(sent.audio.file_id, key, actual_url)


async def deliver_recognized_track(message, bot, user_id, track, *, to_playlist, original=None):
    async def job(directory):
        if track is None:
            path = await original_audio(bot, original, directory)
            label = RecognizedTrack("Звук из файла" if original[0] == "upload" else "Звук из ролика")
            if to_playlist:
                _, result = await save_recognized(bot, user_id, label, directory, clip=path)
                await message.reply(result)
            elif path.stat().st_size <= MAX_UPLOAD:
                await message.reply_audio(FSInputFile(path), title=label.title)
                count_files(1)
            else:
                raise MediaError("Аудиодорожка больше лимита отправки Telegram.")
            return
        try:
            async with asyncio.timeout(340):
                if to_playlist:
                    track_id, result = await save_recognized(bot, user_id, track, directory)
                    markup = recognition_buttons(message, user_id, track, original=original, track_id=track_id)
                    await message.reply(result, reply_markup=markup)
                    return
                await send_recording(message, track, directory)
        except (RecordingUnavailable, TimeoutError):
            if original:
                await offer_original(message, user_id, original, track)
                return False
            raise

    await perform(message, user_id, job, "recognition")


async def deliver_collection(message, user_id, url, source):
    """Playlists and albums: tracks go out one by one with a live counter and a stop button."""
    key = (user_id, "collection")
    if key in active:
        await message.reply("Уже скачиваю плейлист. Дождитесь окончания или остановите его.")
        return
    active.add(key)
    limit = 100 if message.chat.type == ChatType.PRIVATE else 10
    code = secrets.token_hex(6)
    collections[code] = {"user": user_id, "stop": False}
    stop = keyboard([[InlineKeyboardButton(text="Остановить", callback_data=f"stop:{code}")]])
    status = await message.reply("Собираю список треков...")
    sent = failed = 0
    items = []

    async def show(text, markup=None):
        try:
            await status.edit_text(text, reply_markup=markup)
        except TelegramAPIError:
            pass

    try:
        try:
            async with asyncio.timeout(90):
                items = (await collection_items(url, source))[:limit]
        except TimeoutError:
            raise MediaError("Площадка слишком долго отдаёт список треков. Попробуйте позже.") from None
        if not items:
            raise MediaError("В плейлисте не нашлось треков.")
        for number, item in enumerate(items, start=1):
            if collections[code]["stop"]:
                break
            if number == 1 or number % 3 == 0:
                await show(f"Плейлист: трек {number} из {len(items)}. Отправлено: {sent}.", stop)
            async with slots:
                with TemporaryDirectory(prefix="saveni-") as directory:
                    try:
                        async with asyncio.timeout(180):
                            track = await collection_track(item, source, Path(directory))
                    except (MediaError, TimeoutError):
                        track = None
                    if track is None:
                        failed += 1
                        continue
                    try:
                        await send_file(message, track)
                        sent += 1
                    except (TelegramAPIError, MediaError, TimeoutError):
                        failed += 1
        summary = f"Готово: отправлено {sent} из {len(items)}."
        if failed:
            summary += f" Не нашлось: {failed}."
        if collections[code]["stop"]:
            summary = f"Остановлено. Отправлено {sent} из {len(items)}."
        if message.chat.type != ChatType.PRIVATE and len(items) == limit:
            summary += " В группах отправляю до 10 треков, весь плейлист — в личке с ботом."
        await show(summary)
    except MediaError as error:
        await show(str(error))
    except Exception as error:
        logging.warning("Collection failed: %s", type(error).__name__)
        await show(f"Плейлист прервался. Отправлено {sent} треков.")
    finally:
        active.discard(key)
        collections.pop(code, None)
        record_request("vk" if source.startswith("vk") else source, sent > 0)


@router.callback_query(F.data.startswith("stop:"))
async def stop_collection(query):
    job = collections.get(query.data.removeprefix("stop:"))
    if not job:
        await query.answer("Загрузка уже завершена.")
        return
    if job["user"] != query.from_user.id:
        await query.answer("Остановить может тот, кто прислал плейлист.", show_alert=True)
        return
    job["stop"] = True
    await query.answer("Останавливаю после текущего трека.")


async def offer_video_retry(message, user_id, url):
    code = register_offer(message, user_id, {"refresh_video": (url, "instagram", "refresh_video")})
    await message.reply("Instagram не отдал видео. Могу заново открыть ролик и обновить ссылку.",
                        reply_markup=keyboard([[InlineKeyboardButton(
                            text="Повторить загрузку", callback_data=f"media:{code}:refresh_video"
                        )]]))


async def process_link(message, user_id, link, source, operation):
    if operation == "audio" and is_collection(link, source):
        await deliver_collection(message, user_id, link, source)
        return

    async def job(directory):
        url, action = link, operation
        if source == "instagram":
            url = await instagram_permalink(link)
            if action == "refresh_video":
                action = "video"
                try:
                    await inspect_gallery(url)
                except (MediaError, TimeoutError):
                    pass
        if action == "recognize":
            try:
                async with asyncio.timeout(140):
                    track = await identify_post(url, source, audd_token, directory)
            except RecognitionUnavailable as error:
                await offer_original(message, user_id, (source, url), reason=str(error))
                return False
            return await send_track_result(message, user_id, track, (source, url))
        if action == "audio" and source == "spotify":
            _, identifier = spotify_reference(url)
            key = f"recognized:https://open.spotify.com/track/{identifier}"
            if not await send_cached(message, key, playlist_markup()):
                await send_recording(message, await spotify_recording(url), directory)
            return
        if action == "audio" and source in MUSIC - {"spotify", "archive"}:
            path = await fetch_music_link(url, source, directory)
            await send_file(message, path)
            return
        try:
            files, description = await fetch(url, source, directory, action)
        except (MediaError, TimeoutError):
            if source != "instagram" or action != "video":
                raise
            files, description = [], ""
        if not files and not description:
            if source == "instagram" and action == "video":
                await offer_video_retry(message, user_id, url)
                return False
            if action == "audio":
                raise MediaError("Не удалось скачать MP3 для этой записи. Попробуйте другую версию.")
            if action.isdecimal() or action == "all":
                raise MediaError("Видео не скачалось. Если ролик длинный, файл может быть больше 50 МБ — "
                                 "выберите качество ниже или скачайте звук.")
            raise MediaError("Не удалось получить файл выбранного типа из этой публикации.")
        await send_files(message, files)
        for offset in range(0, len(description), 3500):
            await message.reply(f"{description[offset:offset + 3500]}\n\n{SIGNATURE}")
    await perform(message, user_id, job, "vk" if source.startswith("vk") else source)


def group_action(source):
    if source in MUSIC:
        return "audio"
    if source in GALLERIES or source == "telegram":
        return "media"
    return "all"


@router.my_chat_member()
async def track_chat_membership(event: ChatMemberUpdated):
    if event.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL}:
        save_chat(event.chat, is_member(event.new_chat_member), int(event.date.timestamp()))


@router.message(F.chat.type == ChatType.PRIVATE, F.text == ADD_GROUP)
async def add_bot_to_group(message, bot):
    username = (await bot.me()).username
    await message.answer(
        "Выберите группу, в которую хотите добавить СЕЙВНИ.",
        reply_markup=keyboard([[InlineKeyboardButton(
            text=ADD_GROUP, url=f"https://t.me/{username}?startgroup=true",
        )]]),
    )


@router.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
@router.message(F.chat.type == ChatType.PRIVATE, F.text == HELP)
async def start(message, bot):
    admin_input.pop(message.from_user.id, None)
    if await authorize(message, bot, message.from_user.id):
        if reel := reel_start_link(message.text or ""):
            await offer_link(message, message.from_user.id, reel, "instagram")
            return
        await message.answer(
            "Пришлите ссылку — я скачаю:\n\n"
            "YouTube — видео в нужном качестве, MP3, описание и обложка\n"
            "Instagram — Reels, видео, фото и карусели альбомом, текст и звук\n"
            "Telegram — посты публичных каналов: текст, фото и видео\n"
            "TikTok, Pinterest, VK, X/Twitter, Reddit\n"
            "SoundCloud, Яндекс Музыка, Spotify — треки и альбомы\n\n"
            "Напишите название песни — поищу MP3 на нескольких площадках.\n"
            "Для Instagram нажмите «Что за трек?», затем «Скачать MP3» или «В плейлист».\n"
            "В любом чате наберите @savenibot и название песни — трек отправится прямо туда.\n"
            "Пришлите голосовое, кружок или видео — узнаю трек. Его можно скачать или добавить в плейлист.\n"
            "Перешлите аудио из Telegram и нажмите «В плейлист».\n\n"
            "Кнопка «Добавить бота в группу» — под полем сообщения.",
            reply_markup=main_keyboard(message.from_user.id),
        )


@router.callback_query(F.data == "subscription")
async def check_subscription(query, bot):
    await query.answer()
    if query.message and await authorize(query.message, bot, query.from_user.id):
        await query.message.reply(
            "Доступ открыт. Пришлите ссылку или название песни.",
            reply_markup=main_keyboard(query.from_user.id) if query.message.chat.type == ChatType.PRIVATE else None,
        )


async def show_admin(message):
    required = channels()
    rows = [[("Добавить канал", "add"), ("Статистика", "stats")]]
    if required:
        rows.append([("Удалить канал", "remove"), ("Опубликовать пост", "post")])
        rows.append([("Сколько подписок нужно", "need")])
    summary = "\n".join(f"• {title}" for _, title, _ in required) or "Каналы пока не добавлены."
    await message.answer(
        f"Обязательные каналы\n{summary}\n\nНужна подписка: {required_label(len(required))}",
        reply_markup=admin_keyboard(rows),
    )


async def show_required_choice(message):
    total = len(channels())
    options = [(str(number), f"need_set:{number}") for number in range(0, total)]
    options.append((f"Все ({total})", "need_set:all"))
    rows = [options[i:i + 4] for i in range(0, len(options), 4)]
    await message.answer(
        f"На сколько каналов из {total} должен быть подписан человек?\n"
        f"Сейчас: {required_label(total)}.\n0 — бот открыт для всех.",
        reply_markup=admin_keyboard(rows + [[("Отмена", "home")]]),
    )


@router.message(Command("admin"), F.chat.type == ChatType.PRIVATE, F.from_user.id.in_(admin_ids))
@router.message(F.chat.type == ChatType.PRIVATE, F.from_user.id.in_(admin_ids), F.text == ADMIN)
async def admin(message):
    admin_input.pop(message.from_user.id, None)
    await show_admin(message)


@router.callback_query(F.data.startswith("manage:"))
async def manage_channels(query, bot):
    if (query.from_user.id not in admin_ids or not query.message
            or query.message.chat.type != ChatType.PRIVATE):
        await query.answer("Доступ закрыт.", show_alert=True)
        return
    await query.answer()
    user_id = query.from_user.id
    action, _, identifier = query.data.removeprefix("manage:").partition(":")
    admin_input.pop(user_id, None)
    message = query.message
    cancel = [("Отмена", "home")]
    if action == "stats":
        await show_statistics(message, bot, int(identifier) if identifier.isdecimal() else 0)
    elif action == "home":
        await show_admin(message)
    elif action == "need":
        await show_required_choice(message)
    elif action == "need_set" and (identifier == "all" or identifier.isdigit()):
        set_setting("required", None if identifier == "all" else int(identifier))
        await message.answer(f"Готово. Нужна подписка: {required_label(len(channels()))}.")
        await show_admin(message)
    elif action == "add":
        admin_input[user_id] = ("add", None)
        await message.answer(
            "Добавь бота в администраторы канала. Затем пришли @имя или https://t.me/имя. "
            "Для закрытого канала пришли числовой ID и ссылку-приглашение через пробел.",
            reply_markup=admin_keyboard([cancel]),
        )
    elif action in {"remove", "post"}:
        rows = [[(title[:60], f"{action}_channel:{channel_id}")]
                for channel_id, title, _ in channels()]
        await message.answer("Выбери канал.", reply_markup=admin_keyboard(rows + [cancel]))
    elif action in {"remove_channel", "post_channel", "delete"} and re.fullmatch(r"-?\d+", identifier):
        channel_id = int(identifier)
        channel = next((row for row in channels() if row[0] == channel_id), None)
        if channel is None:
            await message.answer("Канал уже удалён.")
            await show_admin(message)
        elif action == "remove_channel":
            await message.answer(
                f"Убрать «{channel[1]}» из обязательных подписок?",
                reply_markup=admin_keyboard([[("Удалить", f"delete:{channel_id}")], cancel]),
            )
        elif action == "delete":
            with db:
                db.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
            await message.answer("Канал удалён из обязательных подписок.")
            await show_admin(message)
        else:
            admin_input[user_id] = ("post", channel_id)
            await message.answer(
                f"Пришли текст. Бот опубликует его в канале «{channel[1]}».",
                reply_markup=admin_keyboard([cancel]),
            )


async def add_channel(message, bot, text):
    parts = text.split(maxsplit=1)
    if not parts:
        await message.answer("Пришли адрес канала.")
        return False
    reference = parts[0]
    public_url = re.fullmatch(r"https?://t\.me/([a-zA-Z0-9_]+)/?", reference)
    if public_url:
        reference = f"@{public_url[1]}"
    chat_ref = int(reference) if reference.lstrip("-").isdigit() else reference
    try:
        chat = await bot.get_chat(chat_ref)
        own = await bot.get_chat_member(chat.id, bot.id)
    except TelegramAPIError:
        await message.answer("Канал недоступен. Проверь адрес и права бота, затем пришли его ещё раз.")
        return False
    if chat.type != ChatType.CHANNEL or own.status not in {
        ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR,
    }:
        await message.answer("Добавь бота в администраторы канала, затем пришли адрес ещё раз.")
        return False
    url = f"https://t.me/{chat.username}" if chat.username else parts[1] if len(parts) == 2 else ""
    if not re.fullmatch(r"https://t\.me/(?:\+|joinchat/)?[\w-]+/?", url):
        await message.answer("Для закрытого канала пришли ID и действующую ссылку-приглашение.")
        return False
    with db:
        db.execute("INSERT OR REPLACE INTO channels VALUES (?, ?, ?)", (chat.id, chat.title, url))
    await message.answer(f"Добавлен обязательный канал «{chat.title}».")
    return True


@router.message(
    F.chat.type == ChatType.PRIVATE, F.from_user.id.in_(admin_ids), F.text,
    lambda message: message.from_user.id in admin_input,
)
async def receive_admin_input(message, bot):
    user_id = message.from_user.id
    action, channel_id = admin_input.pop(user_id)
    if action == "add":
        success = await add_channel(message, bot, message.text.strip())
    elif not any(row[0] == channel_id for row in channels()):
        await message.answer("Канал уже удалён.")
        success = True
    else:
        try:
            await bot.send_message(channel_id, message.text)
        except TelegramAPIError:
            await message.answer("Публикация не прошла. Проверь права бота и длину текста.")
            success = False
        else:
            await message.answer("Публикация отправлена.")
            success = True
    if success:
        await show_admin(message)
    else:
        admin_input.setdefault(user_id, (action, channel_id))


def own_private_menu(query, bot):
    """Only restore a button still attached to our message in the requester's private chat."""
    message = query.message
    if (not message or not getattr(message, "text", None) or message.chat.type != ChatType.PRIVATE
            or message.chat.id != query.from_user.id or not message.from_user or message.from_user.id != bot.id
            or not message.reply_markup or not any(button.callback_data == query.data
                for row in message.reply_markup.inline_keyboard for button in row)):
        return None
    return message


def reel_start_link(text):
    if match := re.fullmatch(r"/start(?:@\w+)?\s+reel_([A-Za-z0-9_-]{5,32})", text):
        return f"https://www.instagram.com/reel/{match[1]}/"
    return None


def restore_instagram(query, bot):
    message = own_private_menu(query, bot)
    original = getattr(message, "reply_to_message", None)
    if not original or not original.from_user or original.from_user.id != query.from_user.id:
        return None
    text = original.text or original.caption or ""
    found = find_link(text)
    return found[0] if found and found[1] == "instagram" else reel_start_link(text)


def restore_recognition(query, bot):
    message = own_private_menu(query, bot)
    if not message:
        return None
    lines = message.text.splitlines()
    artist, sep, title = lines[0].partition(" — ")
    if not sep or not artist or not title or len(lines) < 2:
        return None
    if not re.fullmatch(r"https://(?:www\.)?(?:shazam\.com|lis\.tn|song\.link)/\S+", lines[1]):
        return None
    return RecognizedTrack(title, artist, lines[1])


@router.callback_query(F.data.startswith("media:"))
async def choose(query, bot):
    _, code, action = query.data.split(":", maxsplit=2)
    offer = offers.get(code)
    if not offer or offer[0] < time.monotonic() or not query.message:
        if action in {"video", "audio", "all", "text", "photos", "recognize"} and (url := restore_instagram(query, bot)):
            await query.answer()
            if await authorize(query.message, bot, query.from_user.id):
                await process_link(query.message, query.from_user.id, url, "instagram", action)
            return
        if action in {"recognized_mp3", "recognized_save"} and (track := restore_recognition(query, bot)):
            await query.answer()
            if await authorize(query.message, bot, query.from_user.id):
                await deliver_recognized_track(query.message, bot, query.from_user.id, track,
                                               to_playlist=action == "recognized_save")
            return
        await query.answer("Меню истекло. Пришлите запрос заново.", show_alert=True)
        return
    _, user_id, chat_id, actions = offer
    if query.from_user.id != user_id or query.message.chat.id != chat_id or action not in actions:
        await query.answer("Это меню для автора запроса.", show_alert=True)
        return
    await query.answer()
    if await authorize(query.message, bot, user_id):
        if action in {"recognized_mp3", "recognized_save"}:
            track, original = actions[action]
            await deliver_recognized_track(query.message, bot, user_id, track,
                                           to_playlist=action == "recognized_save", original=original)
            return
        if action == "versions":
            await show_versions(query.message, code, actions)
            return
        if action.startswith("song"):
            songs = tuple(value for key, value in actions.items() if key.startswith("song"))
            await deliver_song(query.message, user_id, actions[action], songs)
            return
        url, source, operation = actions[action]
        await process_link(query.message, user_id, url, source, operation)


def forwarded_track(message):
    if message.chat.type != ChatType.PRIVATE or not message.forward_origin:
        return None
    if message.audio:
        return message.audio
    if message.document and playlist_audio_suffix(message.document):
        return message.document
    return None


@router.message(lambda message: forwarded_track(message) is not None)
async def offer_forwarded_track(message, bot):
    if not message.from_user or not await authorize(message, bot, message.from_user.id):
        return
    audio = forwarded_track(message)
    if audio.file_size and audio.file_size > TELEGRAM_DOWNLOAD_LIMIT:
        await message.reply("В плеере доступны аудиофайлы до 20 МБ.")
        return
    await message.reply("Добавить этот трек в ваш плейлист?", reply_markup=playlist_markup(forwarded=True))


@router.message(F.chat.type == ChatType.PRIVATE, F.voice | F.video_note | F.video | F.audio)
async def recognize_message(message, bot):
    if message.chat.type != ChatType.PRIVATE or not await authorize(message, bot, message.from_user.id):
        return
    media = message.voice or message.video_note or message.video or message.audio
    if media.file_size and media.file_size > 20 * 1024 * 1024:
        await message.reply("Пришлите фрагмент до 20 МБ.")
        return

    async def job(directory):
        sample = directory / "sample"
        await bot.download(media, destination=sample)
        try:
            track = await identify(sample, audd_token, directory)
        except RecognitionUnavailable as error:
            await offer_original(message, message.from_user.id, ("upload", media.file_id), reason=str(error))
            return False
        return await send_track_result(message, message.from_user.id, track, ("upload", media.file_id))
    await perform(message, message.from_user.id, job, "recognition")


@router.message(F.text | F.caption)
async def incoming(message, bot):
    text = (message.text or message.caption or "").strip()
    if not message.from_user or text.startswith("/"):
        return
    user_id = message.from_user.id
    private = message.chat.type == ChatType.PRIVATE
    found = find_link(text)
    if not found and not private:
        return
    if not await authorize(message, bot, user_id):
        return
    if not found:
        if "://" in text or not 2 <= len(text) <= 140:
            await message.reply("Пришлите ссылку на поддерживаемую платформу или название песни.")
            return

        async def search(directory):
            await search_and_send(message, user_id, text, directory)
        await perform(message, user_id, search, "search")
        return
    url, source = found
    if source in MUSIC | {"youtube"} and is_collection(url, source):
        await deliver_collection(message, user_id, url, source)
        return
    if not private:
        await process_link(message, user_id, url, source, group_action(source))
        return
    await offer_link(message, user_id, url, source)


async def offer_link(message, user_id, link, source):
    async def show_offer(directory):
        url = await instagram_permalink(link) if source == "instagram" else link
        if source in GALLERIES or source == "telegram":
            if source == "telegram":
                prompt, available = await inspect_telegram(url)
            else:
                prompt, available = await inspect_gallery(url)
            choices = [(label, action) for label, action in (
                ("Видео", "video"), ("Фото", "photos"), ("Текст", "text"),
                ("Звук MP3", "audio"), ("Что за трек?", "recognize"),
            ) if action in available]
        else:
            prompt = await inspect(url, source)
            menu = "music" if source in MUSIC else "vk_wall" if source == "vk_wall" else "video"
            choices = list(MENU[menu])
            if source == "youtube":
                choices.extend([("Текст", "text"), ("Обложка", "thumbnail")])
            elif source == "yandex" and "/track/" in url:
                choices.append(("Обложка", "thumbnail"))
            available = {action for _, action in choices}
        code = register_offer(message, user_id, {action: (url, source, action) for action in available})
        buttons = [InlineKeyboardButton(text=label, callback_data=f"media:{code}:{action}")
                   for label, action in choices]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        if "all" in available:
            rows.append([InlineKeyboardButton(text="Всё сразу", callback_data=f"media:{code}:all")])
        await message.reply(prompt, reply_markup=keyboard(rows))
    await perform(message, user_id, show_offer)


def cached_audio(url):
    row = db.execute("SELECT file_id FROM audio_cache WHERE url = ?", (url,)).fetchone()
    return row[0] if row else None


async def send_cached(message, key, markup):
    file_id = cached_audio(key)
    if not file_id or not track_by_file(db, file_id):
        return False
    try:
        await message.reply_audio(file_id, caption=SIGNATURE, reply_markup=markup)
    except TelegramBadRequest:
        with db:
            db.execute("DELETE FROM audio_cache WHERE file_id = ?", (file_id,))
        return False
    count_files(1)
    return file_id


def remember_audio(file_id, *urls):
    # Only index full catalog downloads. Never index a voice message or a private upload.
    if any(url.startswith("https://") for url in urls):
        row = db.execute("""
            SELECT performer, title FROM tracks
            WHERE file_id = ? AND shareable = 1 AND duration > 31 AND audio_suffix = '.mp3'
        """, (file_id,)).fetchone()
        if row and all(catalog_name(field) for field in row):
            urls = (*urls, catalog_key(*row), "catalog:" + catalog_name(" ".join(row)))
    with db:
        db.executemany("INSERT OR REPLACE INTO audio_cache VALUES (?, ?)",
                       ((url, file_id) for url in dict.fromkeys(urls)))


def remember_inline(result_id, entry):
    now = time.monotonic()
    for key in [key for key, item in inline_offers.items() if item[0] < now]:
        inline_offers.pop(key, None)
    if len(inline_offers) >= 2000:
        inline_offers.pop(next(iter(inline_offers)))
    inline_offers[result_id] = (now + 1800, *entry)


def thumbnail_for(url, source):
    if source == "youtube":
        video = re.search(r"[?&]v=([a-zA-Z0-9_-]{11})", url)
        if video:
            return f"https://i.ytimg.com/vi/{video[1]}/default.jpg"
    return None


@router.inline_query()
async def inline_search(query: InlineQuery, bot):
    """Typing @bot <song> in any chat lists tracks from every catalog."""
    text = " ".join(query.query.split())
    if len(text) < 2:
        await query.answer([], cache_time=5, is_personal=True, button=InlineQueryResultsButton(
            text="Напишите название песни или исполнителя", start_parameter="inline"))
        return
    allowed, *_ = await subscription_state(bot, query.from_user.id)
    if not allowed:
        await query.answer([], cache_time=5, is_personal=True, button=InlineQueryResultsButton(
            text="Подпишитесь на каналы, чтобы искать музыку", start_parameter="subscribe"))
        return
    tracks = []
    try:
        async with asyncio.timeout(8):
            async for tracks in search_song_updates(text):
                pass
    except (TimeoutError, MediaError):
        pass
    results = []
    tracks = sorted(tracks, key=lambda item: match_score(text, item[2], item[3], item[1]), reverse=True)
    for url, source, title, artist in tracks[:12]:
        result_id = sha1(url.encode()).hexdigest()[:32]
        file_id = cached_audio(url)
        if file_id:
            track_id = track_by_file(db, file_id)
            results.append(InlineQueryResultCachedAudio(
                id=result_id, audio_file_id=file_id, caption=SIGNATURE,
                reply_markup=playlist_markup(track_id) if track_id else None))
            continue
        remember_inline(result_id, (url, source, title, artist))
        name = f"{artist} — {title}" if artist and artist.casefold() not in title.casefold() else title
        results.append(InlineQueryResultArticle(
            id=result_id, title=title[:120],
            description=" · ".join(filter(None, [artist[:80], SEARCH_SOURCES.get(source, source)])),
            thumbnail_url=thumbnail_for(url, source),
            input_message_content=InputTextMessageContent(message_text=f"Загружаю: {name[:200]}"),
            reply_markup=keyboard([[InlineKeyboardButton(text="Загрузка...", callback_data="inline_wait")]]),
        ))
    if not results:
        await query.answer([], cache_time=30, is_personal=True, button=InlineQueryResultsButton(
            text="Ничего не нашлось. Уточните название", start_parameter="inline"))
        return
    await query.answer(results, cache_time=120, is_personal=True)


@router.message(Command("playlist"), F.chat.type == ChatType.PRIVATE)
@router.message(F.chat.type == ChatType.PRIVATE, F.text == PLAYLIST)
async def open_playlist(message):
    if not webapp_url:
        await message.answer("Плейлист пока не подключён.")
        return
    count, = db.execute("SELECT COUNT(*) FROM playlist WHERE user_id = ?",
                        (message.from_user.id,)).fetchone()
    text = (f"В плейлисте треков: {count}." if count else
            "Плейлист пуст. Нажмите «В плейлист» под любым треком, и он появится здесь.")
    await message.answer(text, reply_markup=keyboard([[InlineKeyboardButton(
        text="Открыть плейлист", web_app=WebAppInfo(url=webapp_url))]]))


@router.callback_query(F.data.regexp(r"^pl(?::(?:\d+|forwarded))?$"))
async def add_track(query, bot):
    """Any listener can save the track under a message to their own playlist."""
    _, _, identifier = query.data.partition(":")
    audio = getattr(query.message, "audio", None) if query.message else None
    if identifier == "forwarded":
        original = getattr(query.message, "reply_to_message", None)
        if not original or not original.from_user or original.from_user.id != query.from_user.id:
            await query.answer("Перешлите трек боту ещё раз.", show_alert=True)
            return
        audio = forwarded_track(original)
        if not audio or (audio.file_size and audio.file_size > TELEGRAM_DOWNLOAD_LIMIT):
            await query.answer("Нужно переслать аудио до 20 МБ.", show_alert=True)
            return
        if not await authorize(query.message, bot, query.from_user.id, notify=False):
            await query.answer("Проверьте подписку на каналы и попробуйте ещё раз.", show_alert=True)
            return
        track_id = save_track(db, audio, shareable=False)
    elif audio:
        if audio.file_size and audio.file_size > TELEGRAM_DOWNLOAD_LIMIT:
            await query.answer("Для плеера нужен файл до 20 МБ. Запросите трек у бота ещё раз.", show_alert=True)
            return
        track_id = save_track(db, audio)
    elif identifier:
        track_id = int(identifier)
        if not db.execute("SELECT 1 FROM tracks WHERE id = ? AND shareable = 1", (track_id,)).fetchone():
            await query.answer("Трек не найден. Скачайте его заново.", show_alert=True)
            return
    else:
        await query.answer("Не удалось найти трек в этом сообщении.", show_alert=True)
        return
    added = add_to_playlist(db, query.from_user.id, track_id)
    hint = f" Откройте его в @{bot_username} кнопкой «{PLAYLIST}»." if webapp_url else ""
    await query.answer(("Добавлено в плейлист." if added else "Этот трек уже в плейлисте.") + hint)


@router.callback_query(F.data == "inline_wait")
async def inline_wait(query):
    await query.answer("Трек загружается, подождите несколько секунд.")


@router.chosen_inline_result()
async def deliver_inline(chosen: ChosenInlineResult, bot):
    entry = inline_offers.get(chosen.result_id)
    if not entry or not chosen.inline_message_id:
        return
    _, url, source, title, artist = entry
    message_id = chosen.inline_message_id
    user_id = chosen.from_user.id

    async def fail(text):
        try:
            await bot.edit_message_text(inline_message_id=message_id, text=text)
        except TelegramAPIError:
            pass

    allowed, *_ = await subscription_state(bot, user_id)
    if not allowed:
        await fail(f"Подпишитесь на каналы в @{bot_username}, чтобы скачивать музыку.")
        return
    file_id = None
    try:
        async with slots, asyncio.timeout(300):
            with TemporaryDirectory(prefix="saveni-") as directory:
                track, actual_url = await fetch_song((url, source, title, artist), Path(directory))
                playable = await fit_playlist(track, TELEGRAM_DOWNLOAD_LIMIT)
                if not playable:
                    raise MediaError("Эта запись слишком длинная для плеера. Скачайте её в личном чате с ботом.")
                # An inline message can only take an already uploaded file, so the track
                # goes through the user's chat with the bot first and is removed right away.
                try:
                    cover = await audio_cover(track)
                    sent = await bot.send_audio(
                        user_id, FSInputFile(playable), title=title[:64] or None,
                        performer=artist[:64] or None, disable_notification=True,
                        thumbnail=FSInputFile(cover) if cover else None,
                    )
                except TelegramForbiddenError:
                    await fail(f"Откройте @{bot_username} и нажмите «Старт», затем выберите трек ещё раз.")
                    record_request("inline", False)
                    return
                track_id = save_track(db, sent.audio)
                await cache_upload(sent.audio, playable)
                file_id = sent.audio.file_id
                try:
                    await bot.delete_message(user_id, sent.message_id)
                except TelegramAPIError:
                    pass
    except MediaError as error:
        await fail(str(error))
    except TimeoutError:
        await fail("Источник слишком долго отвечает. Попробуйте другую версию.")
    except Exception as error:
        logging.warning("Inline delivery failed: %s", type(error).__name__)
        await fail("Не удалось загрузить трек. Попробуйте другую версию.")
    if file_id is None:
        record_request("inline", False)
        return
    remember_audio(file_id, url, actual_url)
    try:
        await bot.edit_message_media(inline_message_id=message_id,
                                     media=InputMediaAudio(media=file_id, caption=SIGNATURE),
                                     reply_markup=playlist_markup(track_id))
    except TelegramAPIError:
        await fail("Трек скачан, но Telegram не дал заменить сообщение. Выберите его ещё раз.")
        record_request("inline", False)
        return
    record_request("inline", True)


class EnvironmentSession(AiohttpSession):
    """Use the host's HTTP proxy and certificate trust when configured."""

    client = None

    async def create_session(self):
        if self.client is None or self.client.closed:
            self.client = aiohttp.ClientSession(trust_env=True)
        return self.client

    async def close(self):
        if self.client is not None and not self.client.closed:
            await self.client.close()
            await asyncio.sleep(0.25)


async def main():
    global db, server
    token = os.environ.get("BOT_TOKEN")
    if not token or not admin_ids:
        raise SystemExit("Set BOT_TOKEN and ADMIN_IDS before starting.")
    data = Path(os.getenv("DATA_DIR", "data"))
    data.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(data / "settings.sqlite3") as db:
        db.execute("CREATE TABLE IF NOT EXISTS channels (id INTEGER PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL)")
        init_statistics(db)
        init_playlists(db)
        db.execute("CREATE TABLE IF NOT EXISTS audio_cache (url TEXT PRIMARY KEY, file_id TEXT NOT NULL)")
        async with Bot(token, session=EnvironmentSession()) as bot:
            me = await bot.me()
            if me.username:
                set_signature(me.username)
            server = PlaylistServer(bot, token, db, data)
            await server.start(int(os.getenv("WEBAPP_PORT", "8080")))
            try:
                await bot.set_my_commands([
                    BotCommand(command="start", description="Начать и как пользоваться"),
                    BotCommand(command="playlist", description="Мой плейлист"),
                ])
            except TelegramAPIError as error:
                logging.warning("Commands not set: %s", error)
            if webapp_url:
                try:
                    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                        text="Плейлист", web_app=WebAppInfo(url=webapp_url)))
                except TelegramAPIError as error:
                    logging.warning("Menu button not set: %s", error)
            dispatcher = Dispatcher()
            dispatcher.include_router(router)
            await dispatcher.start_polling(
                bot, polling_timeout=15, allowed_updates=dispatcher.resolve_used_update_types(),
            )


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("aiogram.dispatcher").setLevel(logging.INFO)
    asyncio.run(main())
