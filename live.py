"""Nahrávání živého streamu (YouTube, Twitch, Kick) po částech. Každá hotová část se předá ke zpracování na klipy."""
import subprocess
import time
from pathlib import Path

from platform_utils import ffmpeg_path, hidden_subprocess_kwargs

MIN_PART_S = 90          # kratší zbytek na konci streamu se zahodí


def _ydl_opts():
    from downloader import _base_opts
    return _base_opts() | {"skip_download": True, "noplaylist": True, "format": "best[height<=1080]/best"}


def _http_json(url, data=None, headers=None):
    import json
    import urllib.request
    h = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"} | (headers or {})
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data else None, headers=h)
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _iso_ts(txt):
    from datetime import datetime, timezone
    t = str(txt).strip().replace("Z", "+00:00").replace(" ", "T")
    d = datetime.fromisoformat(t)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def stream_start(url):
    """Kdy stream skutečně začal (unix čas) podle Twitche / Kicku, nebo None."""
    import re
    try:
        m = re.match(r"https?://(?:[\w-]+\.)?twitch\.tv/(\w+)", url)
        if m:
            q = {"query": 'query{user(login:"%s"){stream{createdAt}}}' % m.group(1)}
            d = _http_json("https://gql.twitch.tv/gql", q, {"Client-ID": "kimne78kx3ncx6brgo4mv6wki5h1ko", "Content-Type": "application/json"})
            ts = (((d.get("data") or {}).get("user") or {}).get("stream") or {}).get("createdAt")
            return _iso_ts(ts) if ts else None
        m = re.match(r"https?://(?:www\.)?kick\.com/([\w-]+)", url)
        if m:
            d = _http_json(f"https://kick.com/api/v2/channels/{m.group(1)}/livestream")
            ts = ((d.get("data") or {}).get("created_at"))
            return _iso_ts(ts) if ts else None
    except Exception:  # noqa: BLE001
        return None
    return None


_PROBE = {}
_PROBE_LOCK = {}


def probe(url):
    """Vrátí {live: bool, title, id}. Nikdy nevyhodí chybu (neznámé = ne živé). Výsledek se 45 s pamatuje (kontrola seznamu streamerů a otevření streamu ho sdílí)."""
    import threading
    with _PROBE_LOCK.setdefault(url, threading.Lock()):
        hit = _PROBE.get(url)
        if hit and time.time() - hit[0] < 45:
            return dict(hit[1])
        res = _probe(url)
        _PROBE[url] = (time.time() - (0 if res.get("id") or res.get("live") else 40), res)      # neúspěch se pamatuje jen chvíli
        return dict(res)


def _probe(url):
    try:
        import threading

        import yt_dlp
        box = {}
        th = None
        if "twitch.tv" in url or "kick.com" in url:      # začátek vysílání se zjišťuje souběžně s načtením streamu
            th = threading.Thread(target=lambda: box.update(st=stream_start(url)), daemon=True)
            th.start()
        with yt_dlp.YoutubeDL(_ydl_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
        is_live = bool(info.get("is_live")) or info.get("live_status") == "is_live"
        st = info.get("release_timestamp") or info.get("timestamp")
        if is_live and not (isinstance(st, (int, float)) and 0 < time.time() - st < 86400 * 2):
            if th:
                th.join(timeout=6)
            st = box.get("st") or (stream_start(url) if not th else None) or st
        return {"live": is_live,
                "start_ts": st,
                "was_live": bool(info.get("was_live")) or info.get("live_status") in ("was_live", "post_live"),
                "title": info.get("title") or url, "id": info.get("id") or ""}
    except Exception:  # noqa: BLE001
        return {"live": False, "start_ts": None, "was_live": False, "title": url, "id": ""}


def _resolve(url):
    """Aktuální přímý odkaz na proud (platnost vyprší, proto se zjišťuje před každou částí)."""
    import yt_dlp
    with yt_dlp.YoutubeDL(_ydl_opts()) as ydl:
        info = ydl.extract_info(url, download=False)
    if not (info.get("is_live") or info.get("live_status") == "is_live"):
        return None, None
    return info["url"], info.get("http_headers") or {}


def record(url, out_dir, session, chunk_s, on_part, should_stop, on_status, log=print):
    """Nahrává po částech dlouhých chunk_s sekund. on_part(path, index) se volá po každé hotové části."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    idx, fails = 0, 0
    while not should_stop():
        try:
            direct, headers = _resolve(url)
        except Exception as e:  # noqa: BLE001
            direct, headers = None, None
            log(f"Zjištění proudu selhalo: {e}")
        if not direct:
            fails += 1
            if fails >= 4:            # stream skončil (nebo se nedá otevřít)
                log("Stream skončil.")
                return
            on_status(f"Čekám na stream… ({fails}/4)")
            for _ in range(15):
                if should_stop():
                    return
                time.sleep(1)
            continue
        fails = 0
        idx += 1
        path = out_dir / f"{session}-{idx:03d}.mkv"
        cmd = [ffmpeg_path(), "-y", "-loglevel", "error",
               "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"]
        if headers:
            cmd += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
        cmd += ["-i", direct, "-t", str(chunk_s), "-c", "copy", str(path)]
        on_status(f"Nahrávám živě: část {idx}")
        started = time.time()
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, **hidden_subprocess_kwargs())
        last = 0
        while proc.poll() is None:
            el = time.time() - started
            if el - last >= 5:
                last = el
                on_status(f"Nahrávám živě: část {idx}, {int(el // 60)} z {int(chunk_s // 60)} min", min(99, int(100 * el / chunk_s)))
            if should_stop():
                try:
                    proc.stdin.write(b"q")      # korektně dokončí soubor
                    proc.stdin.flush()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
            time.sleep(1)
        length = time.time() - started
        if path.exists() and length >= MIN_PART_S and path.stat().st_size > 50_000:
            on_part(path, idx, started)
        else:
            path.unlink(missing_ok=True)
            if not should_stop() and length < MIN_PART_S:
                fails += 1
                if fails >= 4:
                    log("Stream skončil.")
                    return
