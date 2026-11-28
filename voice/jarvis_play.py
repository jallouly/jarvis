#!/usr/bin/env python3
"""jarvis-play — actually play something (not just open a search page).

  jarvis-play youtube "bad bunny tití me preguntó"   -> finds the first YouTube video and opens it (plays)
  jarvis-play tidal                                  -> opens TIDAL and presses play
Prints what it played, exit 1 if nothing found.
"""
import json, re, subprocess, sys, urllib.parse, urllib.request
from pathlib import Path

OPEN = str(Path.home() / ".local/bin/jarvis-open")
MEDIA = str(Path.home() / ".local/bin/jarvis-media")


def youtube(query):
    url = "https://www.youtube.com/results?" + urllib.parse.urlencode({"search_query": query})
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"})
    html = urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "replace")
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", html)
    if m:  # walk the result list for the first real video (skips ads/shorts shelves)
        def walk(o):
            if isinstance(o, dict):
                if "videoRenderer" in o and o["videoRenderer"].get("videoId"):
                    v = o["videoRenderer"]
                    title = "".join(r.get("text", "") for r in v.get("title", {}).get("runs", []))
                    return v["videoId"], title
                for x in o.values():
                    r = walk(x)
                    if r: return r
            elif isinstance(o, list):
                for x in o:
                    r = walk(x)
                    if r: return r
        hit = walk(json.loads(m.group(1)))
        if hit:
            return hit
    ids = re.findall(r'"videoId":"([\w-]{11})"', html)
    return (ids[0], query) if ids else (None, None)


def main():
    if len(sys.argv) < 2:
        print(__doc__); sys.exit(1)
    where, q = sys.argv[1].lower(), " ".join(sys.argv[2:]).strip()
    if where in ("youtube", "yt"):
        if not q:
            subprocess.run([OPEN, "https://www.youtube.com"]); return
        vid, title = youtube(q)
        if not vid:
            print(f"nothing found on YouTube for '{q}'"); sys.exit(1)
        subprocess.run([OPEN, f"https://www.youtube.com/watch?v={vid}&autoplay=1"], stdout=subprocess.DEVNULL)
        print(f"playing on YouTube: {title}")
    elif where in ("tidal", "music"):
        subprocess.run([OPEN, "tidal"], stdout=subprocess.DEVNULL)
        subprocess.run([MEDIA, "play"])
        print("TIDAL opened and play sent" + (f" (search '{q}' in TIDAL yourself — no search API)" if q else ""))
    else:
        print("use: jarvis-play youtube <what> | jarvis-play tidal"); sys.exit(1)


if __name__ == "__main__":
    main()
