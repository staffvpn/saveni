"""Public iTunes catalog lookups for playlist recommendations."""

import asyncio
import time
from collections import Counter

import aiohttp


_cache = {}


def artist_name(value):
    return value.split(",", 1)[0].strip()


async def catalog(endpoint, **params):
    key = endpoint, tuple(sorted(params.items()))
    now = time.monotonic()
    cached = _cache.get(key)
    if cached and cached[0] > now:
        return cached[1]
    async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=7)) as session:
        async with session.get(f"https://itunes.apple.com/{endpoint}",
                               params={"entity": "song", "country": "US", **params}) as response:
            response.raise_for_status()
            payload = await response.json(content_type=None)
    tracks = []
    for item in payload.get("results", []):
        track_id = item.get("trackId")
        title, artist = item.get("trackName"), item.get("artistName")
        if type(track_id) is int and track_id > 0 and title and artist:
            tracks.append({"id": track_id, "title": title, "artist": artist})
    if len(_cache) >= 128:
        _cache.pop(next(iter(_cache)))
    _cache[key] = (time.monotonic() + 600, tracks)
    return tracks


def track_title(title):
    title = title.casefold()
    for marker in (" (feat.", " (featuring ", " (ft."):
        title = title.split(marker, 1)[0]
    return " ".join(title.split())


async def recommend_tracks(seeds, saved):
    artists = Counter(artist_name(artist) for artist in seeds if artist.strip())
    names = [name for name, _ in artists.most_common(2) if name]
    batches = await asyncio.gather(*(catalog("search", term=name, attribute="artistTerm",
                                             media="music", limit=24) for name in names),
                                   return_exceptions=True)
    if batches and all(isinstance(batch, Exception) for batch in batches):
        raise batches[0]
    seen = {(artist_name(artist).casefold(), track_title(title)) for artist, title in saved}
    recommendations = []
    for name, batch in zip(names, batches):
        if isinstance(batch, Exception):
            continue
        count = 0
        for track in batch:
            key = artist_name(track["artist"]).casefold(), track_title(track["title"])
            if key[0] != name.casefold() or key in seen:
                continue
            seen.add(key)
            recommendations.append(track)
            count += 1
            if count == 5:
                break
    return recommendations


async def recommended_track(track_id):
    tracks = await catalog("lookup", id=track_id)
    return next((track for track in tracks if track["id"] == track_id), None)
