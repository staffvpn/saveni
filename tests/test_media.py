import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import media


class MusicTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.recent = media.RecentRecordings()
        self.enterContext(patch.multiple(media, SEARCH_CACHE={}, SONG_DURATIONS={}, REEL_HINTS={},
                                         RECENT_RECORDINGS=self.recent))
        self.addCleanup(self.clear_recent)

    def clear_recent(self):
        for key in list(self.recent.items):
            self.recent.discard(key)

    async def tone(self, length=5):
        path = self.directory / f"tone-{length}.mp3"
        await media.run("ffmpeg", "-loglevel", "error", "-nostdin", "-y", "-f", "lavfi", "-i",
                        f"sine=frequency=440:duration={length}", "-b:a", "320k", str(path))
        return path

    async def test_multiple_windows_and_fallback(self):
        path = await self.tone(40)
        song = media.RecognizedTrack("Song", "Singer")
        with patch.object(media, "identify_with_audd", side_effect=TimeoutError) as audd, \
                patch.object(media, "identify_with_shazam", side_effect=[None, None, song]) as shazam, \
                patch.object(media, "extract_audio", wraps=media.extract_audio) as extract:
            self.assertEqual(await media.identify(path, "fake", self.directory), song)
            audd.assert_awaited_once()
            self.assertEqual(shazam.await_count, 3)
            offsets = [call.kwargs["start"] for call in extract.await_args_list]
            self.assertEqual([round(x) for x in offsets], [0, 14, 28])

    async def test_short_audio_no_duplicate_recognition(self):
        path = await self.tone()
        with patch.object(media, "identify_with_shazam", return_value=None) as shazam:
            self.assertIsNone(await media.identify(path, None, self.directory))
            shazam.assert_awaited_once()

    async def test_broken_service_distinct_from_missing_sound(self):
        path = await self.tone()
        with patch.object(media, "fetch", return_value=([path], "")), \
                patch.object(media, "identify_with_shazam", side_effect=media.MediaError()), \
                patch.object(media, "gallery_info", return_value=([], "")):
            with self.assertRaises(media.RecognitionUnavailable):
                await media.identify_post("link", "instagram", None, self.directory)

    async def test_adjusted_audio_when_original_speed_does_not_match(self):
        path = await self.tone(10)
        track = media.RecognizedTrack("Song", "Singer")
        with patch.object(media, "identify_with_shazam", side_effect=[None, None, track]) as shazam:
            self.assertEqual(await media.identify(path, None, self.directory), track)
            self.assertEqual(shazam.await_count, 3)
            self.assertTrue(shazam.await_args.args[0].exists())

    async def test_ambiguous_upload_must_pass_audio_check(self):
        path = await self.tone(15)
        track = media.RecognizedTrack("Song (2022 Remaster)", "Singer", isrc="USABC1234567")
        self.assertIn("singer song", media.recording_queries(track.title, track.artist))
        candidates = [("wrong", "youtube", "Song", "Label 1"), ("right", "lmusic", "Song", "Label 2")]
        other = media.RecognizedTrack("Song", "Other", isrc="USXYZ1234567")
        with patch.object(media, "best_matches", return_value=candidates), \
                patch.object(media, "fetch", return_value=([path], "")), \
                patch.object(media, "identify_with_shazam", side_effect=[other, track]):
            self.assertEqual(await media.fetch_recognized_track(track, self.directory), (path, "right"))

    async def test_tagged_instagram_music_when_video_unavailable(self):
        items = [(3, "image", {"audio_title": "Song", "audio_artist": ["Artist"]})]
        with patch.object(media, "fetch", return_value=([], "")), \
                patch.object(media, "gallery_info", return_value=(items, "")):
            song = await media.identify_post("url", "instagram", None, self.directory)
            self.assertEqual(song.name, "Artist — Song")
        for title in ("Original Audio", "Оригинальная аудиодорожка", ""):
            self.assertIsNone(media.instagram_track([(3, "image", {"audio_title": title, "audio_artist": "Author"})]))

    async def test_reel_reuses_audio_stream_and_recognition(self):
        url = "https://www.instagram.com/reel/abc/"
        cdn = "https://scontent.cdninstagram.com/path/audio.m4a"
        info = {"formats": [{"ext": "m4a", "acodec": "aac", "vcodec": "none", "url": cdn}]}
        sample = await self.tone(8)
        track = media.RecognizedTrack("Song", "Artist")
        with patch.object(media, "gallery_info", return_value=([], "")), \
                patch.object(media, "ytdlp_metadata", return_value=info), \
                patch.object(media, "download_urls", return_value=[sample]) as download, \
                patch.object(media, "identify", return_value=track) as recognize:
            _, actions = await media.inspect_gallery(url)
            self.assertIn("recognize", actions)
            for _ in range(2):
                self.assertEqual(await media.identify_post(url, "instagram", None, self.directory), track)
            download.assert_awaited_once_with([(cdn, ".m4a")], self.directory, allow_redirects=False)
            recognize.assert_awaited_once()
        media.REEL_HINTS[url] = (0, cdn, track)
        self.assertEqual(media.reel_hint(url), (None, None))

    async def test_reel_stream_requires_direct_cdn(self):
        for url in ("https://example.com/a", "http://a.cdninstagram.com/audio",
                    "https://a.cdninstagram.com.example.com/a", "https://user@a.cdninstagram.com/a"):
            self.assertIsNone(media.reel_audio_url([{"ext": "m4a", "vcodec": "none", "url": url}]))

    async def test_reel_button_survives_temporary_metadata_failure(self):
        with patch.object(media, "gallery_info", side_effect=TimeoutError), \
                patch.object(media, "ytdlp_metadata", return_value={}):
            _, actions = await media.inspect_gallery("https://www.instagram.com/reel/abc/")
            self.assertIn("recognize", actions)

    async def test_mixed_alphabets_and_versions(self):
        entries = [{"title": "Kosandra", "artist": "Miyagi", "url": "https://soundcloud.com/miyagi/kosandra"}]
        self.assertEqual(len(media.match_songs("soundcloud", entries, {"мияги", "kosandra"})), 1)
        self.assertTrue(media.same_song("Womxn", "Låpsley", "Lapsley - Womxn (Official Audio)", "Label"))
        self.assertTrue(media.same_song("Kosandra", "Мияги", "Kosandra", "Miyagi & Andy Panda"))
        self.assertFalse(media.same_song("Home", "Singer", "Coming Home", "Singer"))
        self.assertFalse(media.same_song("Home", "First Artist", "Home", "Second Artist"))
        self.assertFalse(media.same_song("Home", "Singer", "Home (Cover)", "Singer"))
        self.assertFalse(media.same_song("Home (Remix)", "Singer", "Home", "Singer"))
        self.assertFalse(media.match_songs("soundcloud", [dict(entries[0], duration=30)], {"kosandra"}))

    async def test_transliterated_query_when_only_covers(self):
        original = ("link1", "lmusic", "Kosandra", "Miyagi")
        cover = ("link2", "soundcloud", "Мияги - Kosandra (кавер)", "Singer")
        with patch.object(media, "search_songs", side_effect=[[cover], [original]]) as search:
            ranked = await media.best_matches("Мияги Kosandra")
            self.assertEqual(ranked[0], original)
            self.assertEqual(search.await_args.args[0], "miyagi kosandra")

    async def test_retry_pasted_filename_without_losing_edition(self):
        track = ("file", "soundcloud", "Yellow (Live)", "Coldplay")
        with patch.object(media, "search_songs", side_effect=[media.MediaError(), [track]]) as search:
            result = await media.best_matches("Coldplay — Yellow (Live) [Official Video].mp3")
            self.assertEqual(result, [track])
            self.assertEqual(search.await_args.args[0], "coldplay yellow live")

    async def test_failed_query_does_not_repeat_identical_search(self):
        with patch.object(media, "search_songs", side_effect=media.MediaError("offline")) as search:
            with self.assertRaisesRegex(media.MediaError, "offline"):
                await media.best_matches("Artist Song")
            search.assert_awaited_once_with("Artist Song")

    async def test_catalog_failure_isolated_and_cached(self):
        async def lookup(source, _):
            if source == "youtube":
                raise KeyError("bad response")
            return [{"title": "Song", "artist": "Artist", "url": "https://soundcloud.com/artist/song"}]

        with patch.object(media, "lookup_songs", side_effect=lookup) as calls, \
                patch.object(media, "active_search_sources", return_value=["youtube", "soundcloud"]), \
                patch.object(media, "search_music_web", return_value=[]):
            self.assertEqual(await media.search_songs("Artist Song"), await media.search_songs(" artist SONG "))
            self.assertEqual(calls.await_count, 2)

    async def test_recognition_exhausts_valid_copies_only(self):
        valid = await self.tone()
        invalid = self.directory / "bad.mp3"
        invalid.write_bytes(b"not audio")
        candidates = [
            ("cover", "youtube", "Song (Cover)", "Singer"),
            ("bad", "lmusic", "Song", "Singer"),
            ("timeout", "youtube", "Singer - Song (Official Music Video)", "Label"),
            ("ok", "soundcloud", "Singer - Song", "Record Label"),
        ]
        with patch.object(media, "best_matches", return_value=candidates), \
                patch.object(media, "fetch", side_effect=[([invalid], ""), TimeoutError, ([valid], "")]) as calls:
            track = media.RecognizedTrack("Song", "Singer")
            self.assertEqual(await media.fetch_recognized_track(track, self.directory), (valid, "ok"))
            self.assertEqual([call.args[0] for call in calls.await_args_list], ["bad", "timeout", "ok"])

    async def test_short_copy_is_not_used_when_duration_known(self):
        selected = ("first", "lmusic", "Song", "Artist")
        alternative = ("second", "soundcloud", "Song", "Artist")
        media.SONG_DURATIONS["second"] = 15
        short, full = await self.tone(8), await self.tone(15)
        with patch.object(media, "fetch", side_effect=[([short], ""), ([full], "")]):
            self.assertEqual(await media.fetch_song(selected, self.directory, [alternative]), (full, "second"))

    async def test_second_pass_tries_guest_credit_and_retries_timeout(self):
        track = media.RecognizedTrack("Song (feat. Guest)", "Artist")
        candidate = ("published", "youtube", "Artist - Song (ft. Guest)", "Label")
        audio = await self.tone(7)
        with patch.object(media, "best_matches", side_effect=[[], [candidate], []]) as search, \
                patch.object(media, "fetch", side_effect=[TimeoutError, ([audio], "")]) as download, \
                patch.object(media.asyncio, "sleep") as backoff:
            result = await media.fetch_recognized_track(track, self.directory)
            self.assertEqual(result, (audio, "published"))
            self.assertEqual(search.await_args_list[1].args[0], "artist song guest")
            self.assertEqual(download.await_count, 2)
            backoff.assert_awaited_once_with(2)

    async def test_permanent_failure_does_not_trigger_network_retry(self):
        candidate = ("blocked", "youtube", "Song", "Artist")
        with patch.object(media, "best_matches", return_value=[candidate]), \
                patch.object(media, "fetch", side_effect=media.MediaError("unavailable")) as download:
            with self.assertRaises(media.RecordingUnavailable):
                await media.fetch_song(candidate, self.directory)
            download.assert_awaited_once()

    async def test_recent_verified_file_survives_job_cleanup_and_source_outage(self):
        audio = await self.tone(36)
        public = ("https://lmusic.kz/mp3/artist-song/1", "lmusic", "Song", "Artist")
        chosen = ("https://soundcloud.com/artist/song", "soundcloud", "Song", "Artist")
        track = media.RecognizedTrack("Song", "Artist")
        with patch.object(media, "best_matches", return_value=[public]), \
                patch.object(media, "fetch", side_effect=[([audio], ""), media.MediaError("offline")]) as fetch:
            first, _ = await media.fetch_recognized_track(track, self.directory)
            data = first.read_bytes()
            first.unlink()
            with tempfile.TemporaryDirectory() as request:
                cached, url = await media.fetch_song(chosen, Path(request))
                self.assertEqual(url, public[0])
                self.assertEqual([request.args[0] for request in fetch.await_args_list], [public[0], chosen[0]])
                self.clear_recent()
                self.assertEqual(cached.read_bytes(), data)
        with patch.object(media, "best_matches", return_value=[]):
            with self.assertRaises(media.RecordingUnavailable):
                await media.fetch_recognized_track(track, self.directory)

    async def test_recent_copy_respects_artist_version_duration_and_storage_limit(self):
        path = await self.tone(35)
        self.recent.limit = path.stat().st_size
        key = ("artist", "song", "")
        self.recent.remember(key, path, "https://music.yandex.ru/track/123")
        self.assertFalse(self.recent.items)
        self.recent.remember(key, path, "https://lmusic.kz/mp3/artist-song/2")
        self.assertIn(key, self.recent.items)
        with patch.object(media, "best_matches", return_value=[]):
            for artist, title, isrc in [("X", "Song", ""), ("Artist", "Song (Live)", ""), ("Artist", "Song", "ID")]:
                with self.assertRaises(media.RecordingUnavailable):
                    await media.resolve_recording(title, artist, self.directory, isrc=isrc)
        self.assertIsNone(await self.recent.retrieve(key, self.directory, 220))
        self.recent.remember(("artist", "other", ""), path, "https://lmusic.kz/mp3/artist-other/3")
        self.assertNotIn(key, self.recent.items)

    async def test_reject_thirty_second_preview(self):
        preview = await self.tone(30)
        with self.assertRaises(media.MediaError):
            await media.checked_mp3([preview])

    async def test_fit_player_preserves_duration(self):
        track = await self.tone(10)
        self.assertEqual(await media.fit_playlist(track, 500000), track)
        smaller = await media.fit_playlist(track, 200000)
        self.assertLess(smaller.stat().st_size, 200000)
        self.assertAlmostEqual((await media.audio_info(smaller))[1], 10, delta=0.1)
        self.assertIsNone(await media.fit_playlist(track, 1000))

    async def test_fallback_for_unavailable_direct_link(self):
        song = await self.tone()
        with patch.object(media, "fetch", side_effect=[media.MediaError(), ([song], "")]), \
                patch.object(media, "ytdlp_metadata", return_value={"track": "Song", "artist": "Singer"}), \
                patch.object(media, "best_matches", return_value=[("url", "lmusic", "Song", "Singer")]):
            path = await media.fetch_music_link("link", "soundcloud", self.directory)
            self.assertEqual(path, song)

    async def test_no_copy_does_not_return_a_different_artist(self):
        with patch.object(media, "best_matches", return_value=[("url", "lmusic", "Song", "Other")]), \
                patch.object(media, "fetch") as fetch:
            with self.assertRaises(media.MediaError):
                await media.fetch_recognized_track(media.RecognizedTrack("Song", "Singer"), self.directory)
            fetch.assert_not_called()
