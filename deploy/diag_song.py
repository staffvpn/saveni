"""Run the bot's own song path for a link and show every step (run inside the service environment)."""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/opt/saveni")
import media  # noqa: E402

real_run = media.run


async def logged_run(*args, **kwargs):
    kwargs["allow_failure"] = False
    try:
        return await real_run(*args, **kwargs)
    except media.MediaError as error:
        name = next((a for a in args if isinstance(a, str) and a.startswith("http")), args[-1])
        print(f"  run failed for {str(name)[:80]}: {error}")
        process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL,
                                                       stderr=asyncio.subprocess.PIPE)
        _, err = await process.communicate()
        lines = [line for line in err.decode(errors="replace").splitlines() if "ERROR" in line or "WARNING" in line]
        print("  stderr:", " | ".join(lines)[-700:])
        raise


async def main():
    print("env:", sorted(key for key in os.environ if "PROXY" in key.upper() or key.startswith(("DATA", "DENO"))))
    print("js runtime:", media.js_runtime())
    media.run = logged_run
    import random
    import aiohttp
    urls = []
    for url in sys.argv[1:]:
        if "/playlist/" in url:
            kind, ident = media.spotify_reference(url)
            async with aiohttp.ClientSession(trust_env=True) as session:
                tracks = media.find_track_list(await media.spotify_embed(session, kind, ident)) or []
            ids = [t.get("uri", "").split(":")[-1] for t in tracks if isinstance(t, dict) and t.get("uri")]
            urls += [f"https://open.spotify.com/track/{i}" for i in random.sample(ids, min(4, len(ids)))]
        else:
            urls.append(url)
    ok = 0
    for url in urls:
        found = media.find_link(url)
        if not found:
            print("LINK", url, "not recognised")
            continue
        print("LINK", url, found)
        with tempfile.TemporaryDirectory() as work:
            try:
                files, _ = await asyncio.wait_for(media.fetch(found[0], found[1], Path(work), "audio"), 300)
                print("  OK", [f"{p.name}:{p.stat().st_size}" for p in files])
                ok += bool(files)
            except Exception as error:
                print("  FAILED", type(error).__name__, error)


    print(f"TOTAL {ok} of {len(urls)}")


asyncio.run(main())
