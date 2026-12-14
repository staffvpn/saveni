import asyncio
import hashlib
import hmac
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import aiohttp
from aiogram.types import Audio

import bot
import media
import webapp


def init_data(user_id):
    fields = {"user": json.dumps({"id": user_id}), "auth_date": str(int(time.time()))}
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.digest(b"WebAppData", b"test-token", hashlib.sha256)
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class PlaylistTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE channels (id INTEGER PRIMARY KEY, title TEXT, url TEXT)")
        self.db.execute("CREATE TABLE audio_cache (url TEXT PRIMARY KEY, file_id TEXT NOT NULL)")
        bot.init_statistics(self.db)
        webapp.init_playlists(self.db)
        self.audio = Audio(file_unique_id="unique", file_id="file", duration=123, file_name="track.mp3",
                           title="Womxn", performer="Låpsley", mime_type="audio/mpeg")
        self.telegram = AsyncMock()
        self.telegram.send_audio.return_value = SimpleNamespace(audio=self.audio, message_id=33)
        self.server = webapp.PlaylistServer(self.telegram, "test-token", self.db, self.directory)
        self.enterContext(patch.multiple(bot, db=self.db, server=self.server, offers={}, audd_token=None,
                                         webapp_url="https://player.example/", admin_ids=set()))
        self.message = SimpleNamespace(
            bot=self.telegram, chat=SimpleNamespace(id=77, type="private"), from_user=SimpleNamespace(id=77),
            text="https://www.instagram.com/reels/CDUMkliABpa/?igsh=test", reply=AsyncMock(), reply_audio=AsyncMock()
        )
        self.message.reply.return_value = self.message
        self.message.edit_text = AsyncMock()
        self.track = media.RecognizedTrack("Womxn", "Låpsley", "https://www.shazam.com/track/506368946/womxn")
        self.file = self.directory / "track.mp3"
        self.file.write_bytes(b"ID3" + b"payload" * 100)
        self.session = await self.enterAsyncContext(aiohttp.ClientSession())
        await self.server.start(0)
        self.addAsyncCleanup(self.server.stop)
        self.url = f"http://127.0.0.1:{self.server.runner.addresses[0][1]}/"

    async def playlist(self, user_id=77):
        async with self.session.get(self.url + "api/playlist", headers={"X-Init-Data": init_data(user_id)}) as response:
            self.assertEqual(response.status, 200)
            return (await response.json())["tracks"]

    async def press(self, label, response):
        buttons = response.kwargs["reply_markup"].inline_keyboard
        button = next(b for row in buttons for b in row if b.text == label)
        query = SimpleNamespace(data=button.callback_data, message=self.message, from_user=self.message.from_user,
                                answer=AsyncMock())
        await bot.choose(query, self.telegram)
        query.answer.assert_awaited()

    async def test_reel_to_playlist_and_download(self):
        with patch.object(bot, "inspect_gallery", return_value=("Reel", {"recognize", "video"})), \
                patch.object(bot, "identify_post", return_value=self.track) as identify, \
                patch.object(bot, "fetch_recognized_track", return_value=(self.file, "url")) as fetch, \
                patch.object(bot, "audio_cover", return_value=None):
            await bot.incoming(self.message, self.telegram)
            offer = self.message.reply.await_args
            await self.press("Что за трек?", offer)
            choices = self.message.reply.await_args
            self.assertIn(self.track.name, choices.args[0])
            self.assertEqual([b.text for b in choices.kwargs["reply_markup"].inline_keyboard[0]],
                             ["Скачать MP3", "В плейлист"])
            self.assertEqual(await self.playlist(), [])
            fetch.assert_not_awaited()
            self.telegram.send_audio.assert_not_awaited()
            await self.press("В плейлист", choices)
            self.assertIn("Добавлено", self.message.reply.await_args.args[0])
            buttons = self.message.reply.await_args.kwargs["reply_markup"].inline_keyboard[0]
            self.assertEqual(buttons[1].web_app.url, "https://player.example/?track=1")
            self.assertEqual(identify.await_args.args[0], "https://www.instagram.com/reel/CDUMkliABpa/")
            await self.press("В плейлист", choices)
            self.assertIn("уже в плейлисте", self.message.reply.await_args.args[0])
            await self.press("Скачать MP3", choices)
            fetch.assert_awaited_once()
            self.telegram.send_audio.assert_awaited_once()
            self.message.reply_audio.assert_awaited_once()
            self.assertEqual(self.message.reply_audio.await_args.args[0], "file")
        tracks = await self.playlist()
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]["title"], "Womxn")
        self.assertEqual(await self.playlist(88), [])
        src = self.url + tracks[0]["src"]
        async with self.session.get(src, headers={"Range": "bytes=10-25"}) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(await response.read(), self.file.read_bytes()[10:26])
        async with self.session.get(src + "&download=1") as response:
            self.assertEqual(response.status, 200)
            self.assertIn("attachment", response.headers["Content-Disposition"])
            self.assertEqual(await response.read(), self.file.read_bytes())
        self.telegram.get_file.assert_not_awaited()
        async with self.session.get(src.replace("u=77", "u=88")) as response:
            self.assertEqual(response.status, 403)
        async with self.session.get(self.url + "api/playlist") as response:
            self.assertEqual(response.status, 401)

    async def test_recognized_but_unavailable(self):
        await bot.send_track_result(self.message, 77, self.track, ("instagram", "url"))
        with patch.object(bot, "fetch_recognized_track", side_effect=media.RecordingUnavailable()):
            await self.press("В плейлист", self.message.reply.await_args)
        status = self.message.reply.await_args
        self.assertIn(self.track.name, status.args[0])
        self.assertIn("только звук", status.args[0])
        self.assertEqual(await self.playlist(), [])
        self.telegram.send_audio.assert_not_awaited()

    async def test_service_outage_offers_only_original_after_explicit_choice(self):
        error = media.RecognitionUnavailable("Сервис распознавания временно недоступен.")
        with patch.object(bot, "identify_post", side_effect=error), \
                patch.object(bot, "original_audio", return_value=self.file) as extract:
            await bot.process_link(self.message, 77, self.message.text, "instagram", "recognize")
            prompt = self.message.reply.await_args
            self.assertIn("только звук", prompt.args[0])
            extract.assert_not_awaited()
            self.message.reply_audio.assert_not_awaited()
            await self.press("Скачать MP3", prompt)
            extract.assert_awaited_once()
        self.assertEqual(await self.playlist(), [])
        self.message.reply_audio.assert_awaited_once()

    async def test_clip_requires_separate_choice_and_is_not_shared(self):
        await bot.send_track_result(self.message, 77, None, ("upload", "file-id"))
        self.assertEqual(await self.playlist(), [])
        with patch.object(bot, "original_audio", return_value=self.file), patch.object(bot, "audio_cover", return_value=None):
            await self.press("В плейлист", self.message.reply.await_args)
        self.assertEqual(len(await self.playlist()), 1)
        self.assertIsNone(webapp.track_by_file(self.db, "file"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM audio_cache").fetchone()[0], 0)

    async def test_download_only_then_explicit_save(self):
        await bot.send_track_result(self.message, 77, self.track, ("instagram", "url"))
        choices = self.message.reply.await_args
        self.message.reply_audio.return_value = SimpleNamespace(audio=self.audio)
        with patch.object(bot, "fetch_recognized_track", return_value=(self.file, "url")) as fetch, \
                patch.object(bot, "audio_cover", return_value=None):
            await self.press("Скачать MP3", choices)
            self.message.reply_audio.assert_awaited_once()
            self.assertEqual(await self.playlist(), [])
            await self.press("В плейлист", choices)
            fetch.assert_awaited_once()
        self.telegram.send_audio.assert_not_awaited()
        self.assertEqual(len(await self.playlist()), 1)

    async def test_repeated_search_works_during_catalog_outage(self):
        webapp.save_track(self.db, self.audio)
        bot.remember_audio(self.audio.file_id, "query:låpsley womxn")
        with patch.object(bot, "best_matches", side_effect=media.MediaError("offline")):
            await bot.search_and_send(self.message, 77, "Låpsley    Womxn", self.directory)
        self.assertEqual(self.message.reply_audio.await_args.args[0], "file")

    async def test_recognition_and_pasted_filename_reuse_catalog_during_outage(self):
        webapp.save_track(self.db, self.audio)
        bot.remember_audio("file", "https://soundcloud.com/artist/song")
        track = media.RecognizedTrack("Womxn", "Lapsley")
        with patch.object(bot, "best_matches", side_effect=media.MediaError("offline")), \
                patch.object(bot, "fetch_recognized_track") as fetch:
            await bot.search_and_send(self.message, 77, "LAPSLEY — Womxn.mp3", self.directory)
            self.assertEqual(self.message.reply_audio.await_args.args[0], "file")
            self.assertEqual(await self.playlist(), [])
            self.assertIsNone(bot.cached_recording(media.RecognizedTrack("Womxn (Live)", "Lapsley")))
            await bot.deliver_recognized_track(self.message, self.telegram, 77, track, to_playlist=True)
            fetch.assert_not_awaited()
        self.assertEqual(len(await self.playlist()), 1)

    async def test_private_track_cannot_be_found_by_filename(self):
        webapp.save_track(self.db, self.audio, shareable=False)
        bot.remember_audio("file", "https://soundcloud.com/artist/song")
        with patch.object(bot, "best_matches", side_effect=media.MediaError("offline")):
            with self.assertRaises(media.MediaError):
                await bot.search_and_send(self.message, 77, "Lapsley — Womxn.mp3", self.directory)
        self.message.reply_audio.assert_not_awaited()

    async def test_previous_recognition_button_after_restart_reuses_catalog_audio(self):
        webapp.save_track(self.db, self.audio)
        bot.remember_audio("file", "https://soundcloud.com/artist/song")
        await bot.send_track_result(self.message, 77, self.track, ("instagram", "url"))
        result = self.message.reply.await_args
        self.message.text = result.args[0]
        self.message.reply_markup = result.kwargs["reply_markup"]
        self.telegram.id = 123
        self.message.from_user = SimpleNamespace(id=self.telegram.id)
        bot.offers.clear()
        data = self.message.reply_markup.inline_keyboard[0][1].callback_data
        query = SimpleNamespace(message=self.message, from_user=SimpleNamespace(id=99), data=data, answer=AsyncMock())
        await bot.choose(query, self.telegram)
        self.assertEqual(await self.playlist(99), [])
        query.from_user.id = 77
        with patch.object(bot, "fetch_recognized_track") as fetch:
            await bot.choose(query, self.telegram)
            fetch.assert_not_awaited()
        self.assertEqual((await self.playlist())[0]["title"], self.track.title)
        self.telegram.send_audio.assert_not_awaited()

    async def test_recognition_never_reuses_private_upload(self):
        webapp.save_track(self.db, self.audio, shareable=False)
        bot.remember_audio("file", "https://soundcloud.com/artist/song")
        self.assertIsNone(bot.cached_recording(self.track))

    async def test_spotify_and_recognition_share_full_file_but_do_not_auto_save(self):
        url = "https://open.spotify.com/track/314Yxdn9TQRryVBrhzHl9C"
        track = media.RecognizedTrack(self.track.title, self.track.artist, url)
        self.message.reply_audio.return_value = SimpleNamespace(audio=self.audio)
        with patch.object(bot, "spotify_recording", return_value=track) as lookup, \
                patch.object(bot, "fetch_recognized_track", return_value=(self.file, "https://soundcloud.com/a/b")) as fetch, \
                patch.object(bot, "audio_cover", return_value=None):
            await bot.process_link(self.message, 77, url, "spotify", "audio")
            await bot.process_link(self.message, 77, url + "?si=example", "spotify", "audio")
            await bot.deliver_recognized_track(self.message, self.telegram, 77, self.track, to_playlist=False)
            lookup.assert_awaited_once()
            fetch.assert_awaited_once()
            self.assertEqual(self.message.reply_audio.await_count, 3)
            self.assertEqual(await self.playlist(), [])
            await bot.deliver_recognized_track(self.message, self.telegram, 77, self.track, to_playlist=True)
            self.assertEqual(len(await self.playlist()), 1)
            self.telegram.send_audio.assert_not_awaited()

    async def test_search_and_playlist_button(self):
        self.message.reply_audio.return_value = SimpleNamespace(audio=self.audio, edit_reply_markup=AsyncMock())
        with patch.object(bot, "best_matches", return_value=[("url", "lmusic", "Womxn", "Låpsley")]), \
                patch.object(bot, "fetch_song", return_value=(self.file, "url")), \
                patch.object(bot, "audio_cover", return_value=None):
            await bot.search_and_send(self.message, 77, "Låpsley Womxn", self.directory)
        self.assertEqual(await self.playlist(), [])
        query = SimpleNamespace(data="pl", message=self.message.reply_audio.return_value,
                                from_user=self.message.from_user, answer=AsyncMock())
        await bot.add_track(query, self.telegram)
        self.assertEqual((await self.playlist())[0]["title"], "Womxn")

    async def test_retry_partial_download_and_share_lock(self):
        self.telegram.get_file.return_value = SimpleNamespace(file_path="path", file_size=4)
        pieces = iter([b"a", b"abcd"])

        async def download(path, destination, timeout):
            destination.write_bytes(next(pieces))

        self.telegram.download_file.side_effect = download
        paths = await asyncio.gather(*(self.server.cached("a", "abc") for _ in range(3)))
        self.assertEqual(self.telegram.download_file.await_count, 2)
        self.assertTrue(all(path.read_bytes() == b"abcd" for path in paths))
        self.assertFalse(list(self.server.cache.glob("*.part")))

    async def test_repeated_failures_do_not_poison_cache(self):
        self.telegram.get_file.side_effect = TimeoutError
        with self.assertRaises(webapp.web.HTTPBadGateway):
            await self.server.cached("a", "abc")
        self.assertEqual(list(self.server.cache.iterdir()), [])
        self.assertEqual(len(self.server.locks), 0)

    async def test_restore_instagram_button_and_validate_sender_after_restart(self):
        self.message.text = "https://www.instagram.com/share/Example"
        canonical = "https://www.instagram.com/reel/ReelID/"
        with patch.object(bot, "instagram_permalink", return_value=canonical), \
                patch.object(bot, "inspect_gallery", return_value=("Reel", {"video"})):
            await bot.incoming(self.message, self.telegram)
        offer = self.message.reply.await_args
        self.message.reply_markup = offer.kwargs["reply_markup"]
        self.message.reply_to_message = SimpleNamespace(text=self.message.text, from_user=self.message.from_user)
        self.message.text = offer.args[0]
        self.telegram.id = 123
        self.message.from_user = SimpleNamespace(id=123)
        bot.offers.clear()
        q = SimpleNamespace(message=self.message, data=self.message.reply_markup.inline_keyboard[0][0].callback_data,
                            from_user=SimpleNamespace(id=77), answer=AsyncMock())
        with patch.object(bot, "instagram_permalink", return_value=canonical), \
                patch.object(bot, "fetch", return_value=([self.file], "")) as fetch, patch.object(bot, "send_files") as send:
            await bot.choose(q, self.telegram)
            fetch.assert_awaited_once()
            self.assertEqual(fetch.await_args.args[0], canonical)
            self.assertEqual(fetch.await_args.args[3], "video")
            send.assert_awaited_once()
            self.message.reply_to_message.from_user = SimpleNamespace(id=99)
            await bot.choose(q, self.telegram)
            fetch.assert_awaited_once()
            self.assertTrue(q.answer.await_args.kwargs["show_alert"])
        self.assertEqual(await self.playlist(), [])

    async def test_reel_start_only_opens_menu_and_failed_video_can_be_retried(self):
        self.message.text = "/start reel_ReelID"
        with patch.object(bot, "inspect_gallery", return_value=("Reel", {"video", "audio"})) as lookup, \
                patch.object(bot, "fetch", side_effect=[([], ""), ([self.file], "")]) as fetch, \
                patch.object(bot, "send_files") as send:
            await bot.start(self.message, self.telegram)
            lookup.assert_awaited_once_with("https://www.instagram.com/reel/ReelID/")
            fetch.assert_not_awaited()
            await self.press("Видео", self.message.reply.await_args)
            send.assert_not_awaited()
            await self.press("Повторить загрузку", self.message.reply.await_args)
            send.assert_awaited_once()
            self.assertEqual(fetch.await_count, 2)
            self.assertEqual(lookup.await_count, 2)
        self.assertEqual(await self.playlist(), [])
