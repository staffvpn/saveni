"""Smoke-test one shared Reel. No Telegram requests, no printing input or signed URLs."""
import asyncio
import logging
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from media import audio_info, fetch, identify_post, inspect_gallery, instagram_permalink, reel_media, video_info


async def main():
    code = sys.stdin.readline(66).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", code):
        raise ValueError("Invalid Instagram share code")
    share = "https://www.instagram.com/share/" + code
    url = await instagram_permalink(share)
    _, actions = await inspect_gallery(url)
    hint = reel_media(url)
    print(f"Instagram share resolved={url != share}, video links={len(hint.videos) if hint else 0}")
    if not {"video", "audio", "recognize"} <= actions:
        raise RuntimeError("Missing video, audio or recognition action")
    with TemporaryDirectory() as work:
        videos, _ = await fetch(url, "instagram", Path(work), "video")
        if not videos:
            raise RuntimeError("Missing video")
        video, audio, seconds = await video_info(videos[0])
        print(f"Instagram shared video: {video}, {audio}, {seconds:.2f}s, {videos[0].stat().st_size} bytes")
        if not audio:
            raise RuntimeError("Missing audio stream")
    with TemporaryDirectory() as work:
        audio, _ = await fetch(url, "instagram", Path(work), "audio")
        if not audio:
            raise RuntimeError("Missing extracted MP3")
        codec, length = await audio_info(audio[0])
        if codec != "mp3" or abs(seconds - length) > 2:
            raise RuntimeError("Inconsistent MP3")
        print(f"Instagram shared audio: {codec}, {length:.2f}s, {audio[0].stat().st_size} bytes")
    with TemporaryDirectory() as work:
        track = await identify_post(url, "instagram", None, Path(work))
        print("Instagram shared recognition:", "identified" if track else "original audio only")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(asyncio.wait_for(main(), 180))
    except Exception as error:
        raise SystemExit(f"Instagram shared link failed ({type(error).__name__})") from None
