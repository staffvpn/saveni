import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import media


class ReelTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(media, "REEL_HINTS", {}))
        self.url = "https://www.instagram.com/reel/ExampleId/"
        self.video = "https://video.cdninstagram.com/movie.mp4"
        self.audio = "https://audio.cdninstagram.com/sound.m4a"

    async def test_resolve_ig_share_does_not_follow_external_redirect(self):
        for target, canonical in [
            ("/reels/ExampleId/?igsh=abc", self.url),
            ("https://instagram.com/reel/ExampleId/", self.url),
            ("https://instagram.com.example.com/reel/ExampleId/", None),
            ("https://instagram.com@other.example/reel/ExampleId/", None),
            ("https://www.instagram.com/accounts/login/", None),
            ("http://instagram.com/reel/ExampleId/", None),
        ]:
            with self.subTest(target=target), patch.object(media.aiohttp, "ClientSession") as client:
                session = client.return_value.__aenter__.return_value
                response = SimpleNamespace(status=302, headers={"Location": target})
                session.get = MagicMock()
                session.get.return_value.__aenter__ = AsyncMock(return_value=response)
                link = "https://www.instagram.com/share/ABCdef"
                self.assertEqual(await media.instagram_permalink(link), canonical or link)
                session.get.assert_called_once_with(link, allow_redirects=False)

    def test_select_streams(self):
        video = {"ext": "mp4", "url": self.video}
        dash = dict(video, url=self.video + "?dash", acodec="none")
        formats = [video, dash, dict(video, vcodec="none"), dict(video, has_drm=True),
                   dict(video, url="https://video.cdninstagram.com.bad.site/v"),
                   dict(video, url="https://user@video.cdninstagram.com/v"),
                   dict(video, url="https://video.cdninstagram.com:8443/v")]
        self.assertEqual(media.reel_video_urls(formats), (self.video, dash["url"]))

    async def test_cached_combined_mp4_without_second_page_request(self):
        info = {"formats": [{"ext": "mp4", "url": self.video}], "description": "Reel caption"}
        with patch.object(media, "gallery_info", return_value=([], "")) as gallery, \
                patch.object(media, "ytdlp_metadata", return_value=info) as lookup:
            _, actions = await media.inspect_gallery(self.url)
            self.assertIn("video", actions)
            self.assertIn("audio", actions)

            async def download(items, directory, *, allow_redirects):
                self.assertFalse(allow_redirects)
                self.assertEqual(items, [(self.video, ".mp4")])
                target = directory / "01.mp4"
                await media.run("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=128x128:d=1",
                                "-f", "lavfi", "-i", "sine=duration=1", "-c:v", "libx264", "-c:a", "aac", str(target))
                return [target]

            with patch.object(media, "download_urls", side_effect=download), \
                    patch.object(media, "download_ytdlp", side_effect=AssertionError):
                files, caption = await media.fetch(self.url, "instagram", self.directory, "all")
            gallery.assert_awaited_once()
            lookup.assert_awaited_once()
            self.assertEqual(caption, "Reel caption")
            self.assertEqual([p.suffix for p in files], [".mp4", ".mp3"])
            self.assertEqual((await media.video_info(files[0]))[:2], ("h264", "aac"))
            self.assertEqual((await media.audio_info(files[1]))[0], "mp3")

    async def test_expired_combined_url_and_separate_audio(self):
        folder = self.directory
        video, sound = folder / "video.mp4", folder / "audio.m4a"
        await media.run("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=96x96:d=1",
                        "-c:v", "libx264", str(video))
        await media.run("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1", str(sound))
        async def download(items, directory, *, allow_redirects):
            link, ext = items[0]
            self.assertFalse(allow_redirects)
            if link == self.video + "?expired":
                return []
            source = video if link == self.video else sound
            return [shutil.copyfile(source, directory / ("01" + ext))]
        media.remember_reel(self.url, self.audio, None, (self.video + "?expired", self.video))
        with patch.object(media, "download_urls", side_effect=download):
            files, _ = await media.fetch(self.url, "instagram", folder, "video")
        self.assertEqual((await media.video_info(files[0]))[:2], ("h264", "aac"))

    async def test_carousel_is_not_replaced_with_single_clip(self):
        items = [[3, self.video, {"extension": "mp4"}], [3, self.video + "?part2", {"extension": "mp4"}]]
        with patch.object(media, "gallery_info", return_value=(items, "")):
            await media.inspect_gallery(self.url)
        self.assertIsNone(media.reel_media(self.url))

    async def test_invalid_cached_response_falls_back_to_original_downloader(self):
        media.remember_reel(self.url, None, None, (self.video,))
        async def invalid(items, directory, **kw):
            bad = directory / "01.mp4"
            bad.write_bytes(b"<html>Error</html>")
            return [bad]
        with patch.object(media, "run", return_value=b"") as command, \
                patch.object(media, "download_urls", side_effect=invalid), \
                patch.object(media, "download_ytdlp") as fallback:
            files, _ = await media.fetch(self.url, "instagram", self.directory, "video")
            self.assertEqual(files, [])
            self.assertEqual(command.await_args_list[0].args[0], "ffprobe")
            fallback.assert_awaited_once()
