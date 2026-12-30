"""Podcast Clipper – aplikace s grafickým rozhraním (běží lokálně, otevře se v prohlížeči)."""
import argparse
import datetime
import json
import logging
import multiprocessing
import io
import os
import zipfile
import platform
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_file, send_from_directory

import config
import storage
from downloader import list_channel_videos
from pipeline import load_transcript, prepare_video, process_video, render_clips
from selector import build_prompts, finalize, parse_answer
from platform_utils import FROZEN, data_dir, redirect_output_when_windowed, resource, setup_environment

DATA = data_dir()  # ~/PodcastClipper jako aplikace, složka projektu ze zdrojáků
os.chdir(DATA)

SETTINGS_FILE = DATA / "settings.json"
CHANNELS_FILE = DATA / "channels.json"
JOBS_FILE = DATA / "jobs.json"
UI_DIR = resource("ui")
APP_ID = "podcast-clipper"

app = Flask(__name__)

# ----------------------------------------------------------------- nastavení

INT_KEYS = ("clips_per_video", "min_clip_seconds", "max_clip_seconds", "check_interval_min", "stream_cam_size", "max_transcribe_minutes", "live_chunk_min")
STR_KEYS = ("language", "whisper_model", "whisper_device", "selection_mode", "clip_style", "layout_mode", "stream_cam_corner", "encoder")


_SET_CACHE = {"key": None, "val": {}}
_CFG_BASE = {}


def load_settings():
    """Nastavení se čte z disku jen když se soubor změnil (volá se při každém dotazu UI)."""
    import copy
    try:
        st = SETTINGS_FILE.stat()
    except OSError:
        return {}
    key = (st.st_mtime_ns, st.st_size)
    if _SET_CACHE["key"] != key:
        try:
            _SET_CACHE["val"] = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        _SET_CACHE["key"] = key
    return copy.deepcopy(_SET_CACHE["val"])


def save_settings(s):
    _SET_CACHE["key"] = None
    SETTINGS_FILE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        SETTINGS_FILE.chmod(0o600)  # obsahuje API klíč
    except OSError:
        pass


def has_api_key():
    return bool(os.environ.get("ANTHROPIC_API_KEY") or load_settings().get("api_key"))


def build_cfg():
    import copy
    if not _CFG_BASE:
        _CFG_BASE.update(config.load(str(resource("config.yaml"))))
    cfg = copy.deepcopy(_CFG_BASE)
    cfg["work_dir"] = str(DATA / "work")
    cfg["output_dir"] = str(DATA / "Klipy")
    cfg["state_file"] = str(DATA / "state.json")
    s = load_settings()
    cfg["gemini_key"] = s.get("gemini_key") or ""
    od = str(s.get("output_dir") or "")
    if od and Path(od).is_absolute() and Path(od).is_dir():
        cfg["output_dir"] = od
    for k in STR_KEYS + INT_KEYS[:3] + INT_KEYS[4:-1]:
        if s.get(k) not in (None, ""):
            cfg[k] = s[k]
    if "keep_source" in s:
        cfg["keep_source"] = bool(s["keep_source"])
    cfg["subtitles"].update(s.get("subtitles", {}))
    if cfg.get("selection_mode") not in ("manual", "api", "local", "gemini"):
        cfg["selection_mode"] = "manual"
    if cfg.get("clip_style") not in ("general", "stream"):
        cfg["clip_style"] = "general"
    if cfg.get("encoder") not in ("auto", "cpu", "gpu"):
        cfg["encoder"] = "cpu"
    if cfg.get("layout_mode") not in ("split", "speaker", "stream"):
        cfg["layout_mode"] = "speaker"         # starší „auto“ (dva lidé pod sebou) se mění na jeden záběr
    if cfg.get("stream_cam_corner") not in ("br", "bl", "tr", "tl"):
        cfg["stream_cam_corner"] = "br"
    cfg["stream_cam_size"] = max(10, min(50, int(cfg.get("stream_cam_size") or 26)))
    if s.get("api_key"):
        os.environ["ANTHROPIC_API_KEY"] = s["api_key"]
    return cfg


# ----------------------------------------------------------------- úlohy

jobs = {}
job_order = []
job_queue = queue.Queue()
jobs_lock = threading.Lock()


def _persist_jobs():
    keep = []
    for i in job_order:
        j = jobs.get(i)
        if not j:
            continue
        if j["status"] not in ("done", "error", "waiting", "queued", "running") or j.get("kind") == "live":
            continue
        d = {k: v for k, v in j.items() if k != "log"}
        d["log"] = j["log"][-30:]
        if j["status"] != "waiting":
            d.pop("prompts", None)
        keep.append(d)
    JOBS_FILE.write_text(json.dumps(keep[-100:], ensure_ascii=False), encoding="utf-8")


resume_ids = []


def _load_jobs():
    if JOBS_FILE.exists():
        try:
            for j in json.loads(JOBS_FILE.read_text(encoding="utf-8")):
                if j.get("status") in ("queued", "running"):
                    # přerušená úloha se po spuštění aplikace sama zařadí znovu a naváže na rozdělanou práci
                    j.update(status="queued", stage="Pokračuje po restartu aplikace", pct=0, cancel=False)
                    resume_ids.append(j["id"])
                jobs[j["id"]] = j
                job_order.append(j["id"])
        except (json.JSONDecodeError, KeyError):
            pass


def add_job(url, title=None, source="ručně", start=True, **extra):
    jid = uuid.uuid4().hex[:8]
    job = {
        "id": jid, "url": url, "title": title or url, "source": source,
        "status": "queued", "stage": "Čeká ve frontě", "pct": 0,
        "log": [], "error": None, "clips": 0, "vid": None, "created": time.time(), **extra,
    }
    with jobs_lock:
        jobs[jid] = job
        job_order.append(jid)
    if start:
        job_queue.put(jid)
        with jobs_lock:
            _persist_jobs()
    return job


def _clean_work():
    """Smaže nedokončená a zbytečná stahování. Ponechá jen to, co potřebují čekající úlohy, a perf.json."""
    if build_cfg().get("keep_source"):
        return
    work = DATA / "work"
    if not work.is_dir():
        return
    keep = set()
    for j in jobs.values():
        if j.get("status") in ("waiting", "queued", "running"):
            m = re.search(r"(?:v=|youtu\.be/|shorts/)([\w-]{11})", j.get("url") or "")
            keep |= {j.get("vid"), (j.get("info") or {}).get("id"), m.group(1) if m else None}
    keep.discard(None)
    for p in work.iterdir():
        if p.name == "perf.json" or (p.name.split(".")[0] in keep):
            continue
        try:
            shutil.rmtree(p) if p.is_dir() else p.unlink()
        except OSError:
            pass


def worker():
    while True:
        jid = job_queue.get()
        job = jobs.get(jid)
        if not job or job["status"] == "cancelled":
            continue
        job.update(status="running", stage="Začínám", pct=1, started_at=time.time(), eta_s=None)

        def log(msg):
            job["log"].append(str(msg))
            del job["log"][:-200]

        def progress(pct, stage, **extra):
            if job.get("cancel"):
                raise Cancelled()
            job["pct"], job["stage"] = pct, stage
            started = job.setdefault("started_at", time.time())
            elapsed = time.time() - started
            job["eta_s"] = int(elapsed * (100 - pct) / pct) if pct >= 8 and elapsed > 30 else None
            for k in ("title", "vid"):
                if k in extra:
                    job[k] = extra[k]

        try:
            cfg = build_cfg()
            if job.get("layout") in ("speaker", "split", "stream"):
                cfg["layout_mode"] = job["layout"]         # rozložení zvolené u tohoto videa má přednost před nastavením
            if job.get("section"):
                cfg["download_section"] = tuple(job["section"])
            if job.get("whole_clip"):
                cfg["whole_clip"] = True
            if job.get("keep_recording"):
                cfg["keep_recording"] = True               # nahrávku (část streamu) ponechat, aby šla později otevřít
            if job.get("live"):
                cfg["manual_marks"] = (job.get("marks") or []) + (job.get("ranges") or [])
                cfg["marks_only"] = bool(job.get("marks_only"))
            if job.get("live") or job.get("stream"):
                if job.get("live"):
                    cfg["local_title"] = job["title"]
                cfg.update(clip_style="stream", auto_stream_layout=True, min_clip_seconds=20, max_clip_seconds=55,
                           clips_per_video=12 if job.get("live") else 40, min_score=70)      # počet klipů není pevný: jen ty nejlepší
                if not has_api_key():       # živé části bez klíče Claude: Gemini (zdarma), jinak výběr přímo v počítači
                    cfg["selection_mode"] = "gemini" if cfg["gemini_key"] else "local"
                    if cfg["selection_mode"] == "local":
                        cfg["clips_per_video"] = 6 if job.get("live") else 24          # lokální výběr nezná absolutní kvalitu, proto přísnější strop
            if job.get("phase") == "render":
                # klipy vybrané ručně přes chat: zbývá je vytvořit
                transcript = load_transcript(cfg, job["info"]["id"])
                results = render_clips(job["info"], transcript, job.get("pending_clips") or [], cfg, log, progress)
                job.pop("pending_clips", None)
                job.pop("prompts", None)
                job.update(status="done", pct=100, stage="Hotovo", clips=len(results))
            elif cfg["selection_mode"] in ("api", "local", "gemini") or ((job.get("live") or job.get("stream")) and has_api_key()):
                if cfg["selection_mode"] == "api" and not has_api_key():
                    raise RuntimeError("Chybí API klíč Claude. Vyplň ho v Nastavení, nebo přepni na ruční výběr.")
                results = process_video(job["url"], cfg, log, progress)
                job.update(status="done", pct=100, stage="Hotovo", clips=len(results))
            else:
                info, transcript = prepare_video(job["url"], cfg, log, progress)
                parts = build_prompts(transcript, cfg)
                if not parts:
                    raise RuntimeError("V přepisu není žádný text. Video asi neobsahuje řeč.")
                job.update(info=info, prompts=parts, phase="select", status="waiting", pct=55,
                           stage="Čeká na vás: výběr momentů přes Claude", title=info["title"], vid=info["id"])
        except Cancelled:
            if (job.get("info") or {}).get("path"):
                Path(job["info"]["path"]).unlink(missing_ok=True)
            job["status"] = "cancelled"
            with jobs_lock:
                jobs.pop(jid, None)
                if jid in job_order:
                    job_order.remove(jid)
        except Exception as e:  # noqa: BLE001
            job["log"].append(f"{type(e).__name__}: {e}")
            job.update(status="error", stage="Chyba", error=str(e)[:400] or type(e).__name__)
        with jobs_lock:
            _persist_jobs()


# ----------------------------------------------------------------- kanály

channels_lock = threading.Lock()
wake = threading.Event()


_CH_CACHE = {"key": None, "val": []}


def load_channels():
    import copy
    try:
        st = CHANNELS_FILE.stat()
    except OSError:
        return []
    key = (st.st_mtime_ns, st.st_size)
    if _CH_CACHE["key"] != key:
        try:
            _CH_CACHE["val"] = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []
        _CH_CACHE["key"] = key
    return copy.deepcopy(_CH_CACHE["val"])


def save_channels(chs):
    _CH_CACHE["key"] = None
    CHANNELS_FILE.write_text(json.dumps(chs, ensure_ascii=False, indent=2), encoding="utf-8")


def _channel_name(url):
    m = re.search(r"/(@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+)", url)
    return m.group(1) if m else url


def _eligible(v, cfg):
    if v.get("live_status") in ("is_live", "is_upcoming"):
        return False
    dur = v.get("duration")
    return dur is None or dur >= cfg["min_video_minutes"] * 60


def scan_channel(ch, cfg):
    for v in list_channel_videos(ch["url"], 5):
        if v["id"] in ch["seen"]:
            continue
        ch["seen"].append(v["id"])
        if _eligible(v, cfg):
            add_job(f"https://www.youtube.com/watch?v={v['id']}", v["title"], source=ch["name"])


def watcher_loop():
    last = 0.0
    while True:
        interval = max(5, int(load_settings().get("check_interval_min", 60))) * 60
        if wake.wait(timeout=5) or time.time() - last >= interval:
            wake.clear()
            last = time.time()
            cfg = build_cfg()
            with channels_lock:
                chs = load_channels()
                for ch in chs:
                    if not ch.get("enabled", True):
                        continue
                    try:
                        scan_channel(ch, cfg)
                        ch["error"] = None
                    except Exception as e:  # noqa: BLE001
                        ch["error"] = str(e)[:200]
                    ch["last_check"] = time.time()
                save_channels(chs)


# ----------------------------------------------------------------- API

YT_RE = re.compile(r"^https?://([\w-]+\.)?(youtube\.com|youtu\.be)/", re.I)


_HIDDEN_JOB_KEYS = ("_begin", "cancel", "started_at", "log", "prompts", "pending_clips", "info", "videos")


def app_version():
    try:
        return int(resource("version.txt").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


class Cancelled(Exception):
    pass


update_cache = {"t": 0.0, "data": {}}


@app.get("/api/update")
def api_update():
    """Zjistí na GitHubu, jestli je novější sestavení. Výsledek se na pár hodin zapamatuje."""
    cur = app_version()
    if cur is None:
        return jsonify(available=False)
    if time.time() - update_cache["t"] > 6 * 3600:
        data = {}
        try:
            req = urllib.request.Request("https://api.github.com/repos/patrisproky-blip/podcast-clipper/releases/latest",
                                         headers={"User-Agent": "podcast-clipper", "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=6) as r:
                rel = json.loads(r.read().decode("utf-8"))
            m = re.fullmatch(r"build-(\d+)", rel.get("tag_name", ""))
            if m:
                asset = next((a for a in rel.get("assets", []) if a.get("name") == "PodcastClipper-Setup.exe"), None)
                data = {"latest": int(m.group(1)), "url": rel.get("html_url"),
                        "installer": asset.get("browser_download_url") if asset else None,
                        "size": asset.get("size") if asset else None,
                        "sha256": (asset.get("digest") or "").removeprefix("sha256:") if asset else ""}
        except Exception:  # noqa: BLE001
            data = {}
        update_cache.update(t=time.time(), data=data)
    d = update_cache["data"]
    return jsonify(available=bool(d) and d["latest"] > cur, current=cur, latest=d.get("latest"), url=d.get("url"),
                   can_install=bool(d.get("installer")) and FROZEN and sys.platform == "win32")


UPDATE_PREFIX = "https://github.com/patrisproky-blip/podcast-clipper/releases/download/"
update_state = {"stage": "idle", "pct": 0, "error": None}


def _download_update(d):
    """Stáhne instalátor z vydání, ověří ho a spustí potichu. Aplikace se při tom ukončí a instalátor ji spustí znovu."""
    import hashlib
    try:
        url = d["installer"]
        if not url.startswith(UPDATE_PREFIX):
            raise ValueError("neočekávaná adresa instalátoru")
        dest = Path(tempfile.gettempdir()) / "PodcastClipper-Setup.exe"
        update_state.update(stage="download", pct=0, error=None)
        h = hashlib.sha256()
        req = urllib.request.Request(url, headers={"User-Agent": "podcast-clipper"})
        with urllib.request.urlopen(req, timeout=30) as r, open(dest, "wb") as f:
            total = int(r.headers.get("Content-Length") or d.get("size") or 0)
            got = 0
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                got += len(chunk)
                if total:
                    update_state["pct"] = int(got * 100 / total)
        if d.get("size") and got != d["size"]:
            raise ValueError("stažený soubor je neúplný")
        if d.get("sha256") and h.hexdigest().lower() != d["sha256"].lower():
            raise ValueError("kontrolní součet nesouhlasí")
        update_state.update(stage="install", pct=100)
        subprocess.Popen([str(dest), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"],
                         creationflags=0x00000008 | 0x00000200, close_fds=True)   # odpojený proces
        time.sleep(1.5)
        os._exit(0)
    except Exception as e:  # noqa: BLE001
        update_state.update(stage="error", error=f"{type(e).__name__}: {e}")


@app.post("/api/update/install")
def api_update_install():
    if not (FROZEN and sys.platform == "win32"):
        return jsonify(error="Automatická aktualizace funguje jen v nainstalované aplikaci pro Windows."), 400
    d = update_cache["data"]
    if not d.get("installer") or d.get("latest", 0) <= (app_version() or 0):
        return jsonify(error="Nová verze není k dispozici."), 400
    if update_state["stage"] in ("download", "install"):
        return jsonify(ok=True)
    threading.Thread(target=_download_update, args=(dict(d),), daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/update/status")
def api_update_status():
    return jsonify(update_state)


@app.post("/api/jobs/<jid>/kill")
def api_kill_job(jid):
    """Okamžitě ukončí úlohu, která se jen „zastavuje“: zruší ji, zabije rozdělaná kódování a odebere ji ze seznamu."""
    job = jobs.get(jid)
    if not job:
        abort(404)
    job["cancel"] = True
    if job["status"] == "running":
        try:
            import psutil
            for ch in psutil.Process().children(recursive=True):
                if "ffmpeg" in (ch.name() or "").lower():
                    ch.kill()
        except Exception:  # noqa: BLE001
            pass
    job["status"] = "cancelled"
    with jobs_lock:
        jobs.pop(jid, None)
        if jid in job_order:
            job_order.remove(jid)
        _persist_jobs()
    return jsonify(ok=True)


@app.post("/api/jobs/<jid>/mark")
def api_mark(jid):
    """Označí „tohle byl dobrý moment“: klip kolem něj se vytvoří z právě nahrávané části."""
    j = jobs.get(jid)
    if not j or j.get("kind") != "live" or j["status"] != "running":
        return jsonify(error="Nahrávání už neběží."), 400
    now = time.time()
    if j.get("manual"):
        j["pending"].append({"ws": now - 40, "we": now + 10})
        return jsonify(ok=True, count=len(j["pending"]))
    j["marks"].append(now)
    return jsonify(ok=True, count=len(j["marks"]))


def _hms(t):
    t = int(max(0, t))
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


@app.post("/api/jobs/<jid>/range")
def api_range(jid):
    """Klip z nahrávaného streamu od–do. Čas je na hodinách stránky (nebo od začátku nahrávání, když nejsou k dispozici)."""
    j = jobs.get(jid)
    if not j or j.get("kind") != "live" or not j.get("t0") or (j["status"] != "running" and not (j.get("manual") and j["pieces"])):
        return jsonify(error="Nahrávání neběží."), 400
    body = request.json or {}
    a, b = parse_time(body.get("from")), parse_time(body.get("to"))
    base = j.get("clock0") or j["t0"]
    if a is None or b is None or b - a < 3 or b - a > 900:
        return jsonify(error="Zadej čas od a do (třeba 1:12:30 a 1:13:10), úsek 3 sekundy až 15 minut."), 400
    if base + a < j["t0"] - 1:
        return jsonify(error=f"Tohle je před začátkem nahrávání. Nahrávka začíná v čase {_hms(j['t0'] - base)}."), 400
    if base + a >= time.time():
        return jsonify(error=f"Tenhle čas ještě nebyl nahraný (teď je {_hms(time.time() - base)})."), 400
    if j.get("manual"):
        j["pending"].append({"ws": base + a, "we": base + b})
        threading.Thread(target=dispatch_manual, args=(j, j["title"].removeprefix("Živě: "), "m" + jid[:5]), daemon=True).start()
        return jsonify(ok=True, count=len(j["pending"]))
    j["ranges"].append((base + a, base + b))
    return jsonify(ok=True, count=len(j["ranges"]))


@app.post("/api/jobs/<jid>/sync")
def api_sync(jid):
    """Synchronizace hodin: uživatel zadá, co právě ukazuje přehrávač na stránce streamu."""
    j = jobs.get(jid)
    if not j or j.get("kind") != "live" or not j.get("t0"):
        return jsonify(error="Nahrávání neběží."), 400
    v = parse_time((request.json or {}).get("value"))
    if v is None:
        return jsonify(error="Zadej čas, který právě ukazuje přehrávač (třeba 1:12:05)."), 400
    j["clock0"] = time.time() - v
    j["clock_mode"] = "manual"
    return jsonify(ok=True)


@app.post("/api/jobs/<jid>/marks-only")
def api_marks_only(jid):
    j = jobs.get(jid)
    if not j or j.get("kind") != "live":
        return jsonify(error="Úloha nenalezena."), 404
    j["marks_only"] = bool((request.json or {}).get("value"))
    return jsonify(ok=True)


def _streamer_name(url):
    m = re.search(r"(?:twitch\.tv|kick\.com)/([\w.-]+)|youtube\.com/(@[\w.-]+)", url)
    return (m.group(1) or m.group(2)) if m else url[:40]


@app.get("/api/streamers")
def api_streamers():
    return jsonify(load_settings().get("streamers") or [])


_live_status = {"at": 0.0, "busy": False, "live": {}}


def _refresh_live_status(urls):
    from concurrent.futures import ThreadPoolExecutor
    import live
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            res = list(ex.map(lambda u: bool(live.probe(u)["live"]), urls))
        _live_status["live"] = dict(zip(urls, res))
        _live_status["at"] = time.time()
    finally:
        _live_status["busy"] = False


@app.post("/api/streamers/warm")
def api_streamers_warm():
    """Předběžné zjištění údajů o streamu (při najetí myší), aby se po kliknutí otevřel hned."""
    import live
    url = str((request.get_json(silent=True) or {}).get("url", ""))
    if LIVE_RE.match(url):
        threading.Thread(target=live.probe, args=(url,), daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/streamers/status")
def api_streamers_status():
    """Které z uložených streamerů právě vysílají (výsledek se drží 90 s, zjišťuje se na pozadí)."""
    urls = [x["url"] for x in (load_settings().get("streamers") or [])]
    if urls and not _live_status["busy"] and time.time() - _live_status["at"] > 90:
        _live_status["busy"] = True
        threading.Thread(target=_refresh_live_status, args=(urls,), daemon=True).start()
    return jsonify(live={u: _live_status["live"].get(u, False) for u in urls}, checked=_live_status["at"] > 0)


@app.post("/api/streamers")
def api_streamers_add():
    body = request.get_json(silent=True) or {}
    url = str(body.get("url", "")).strip()
    if not (YT_RE.match(url) or LIVE_RE.match(url)):
        return jsonify(error="Zadej platný odkaz na YouTube, Twitch nebo Kick."), 400
    name = str(body.get("name", "")).strip()[:60] or _streamer_name(url)
    s = load_settings()
    lst = [x for x in (s.get("streamers") or []) if x.get("url") != url]
    lst.append({"name": name, "url": url})
    s["streamers"] = lst[-200:]
    save_settings(s)
    _live_status["at"] = 0.0
    return jsonify(s["streamers"])


@app.delete("/api/streamers")
def api_streamers_del():
    url = str((request.get_json(silent=True) or {}).get("url", ""))
    s = load_settings()
    s["streamers"] = [x for x in (s.get("streamers") or []) if x.get("url") != url]
    save_settings(s)
    return jsonify(s["streamers"])


@app.post("/api/jobs/<jid>/record")
def api_job_record(jid):
    """Z čistého sledování streamu přepne na nahrávání (automaticky nebo ručně)."""
    j = jobs.get(jid)
    if not j or j.get("kind") != "live" or j["status"] != "watching" or not j.get("_begin"):
        return jsonify(error="Tohle sledování už nejde přepnout na nahrávání."), 400
    j["manual"] = (request.get_json(silent=True) or {}).get("live_mode") == "manual"
    j.update(status="running", stage="Připojuji se ke streamu", pct=0)
    j.pop("_begin")()
    return jsonify(_public_job(j))


@app.post("/api/jobs/<jid>/stop")
def api_stop_job(jid):
    job = jobs.get(jid)
    if not job or job["status"] not in ("running", "queued"):
        abort(404)
    job["cancel"] = True
    if job["status"] == "queued":
        job["status"] = "cancelled"
        with jobs_lock:
            jobs.pop(jid, None)
            if jid in job_order:
                job_order.remove(jid)
            _persist_jobs()
    else:
        job["stage"] = "Zastavuji…"
    return jsonify(ok=True)


cap_jobs = {}      # "vid/soubor" -> {"status", "pct", "error"}
_cap_lock = threading.Lock()


def _caption_style(src):
    sc = dict(build_cfg()["subtitles"])
    style = src.get("style", sc.get("style"))
    sc["style"] = style if style in ("karaoke", "box", "plain", "word", "soft", "pill", "neon", "bold", "retro", "underline", "outline") else "karaoke"
    try:
        sc["size"] = max(30, min(140, int(src.get("size") or sc["size"])))
        sc["words_per_line"] = max(1, min(8, int(src.get("words") or sc["words_per_line"])))
    except (TypeError, ValueError):
        pass
    col = re.sub(r"[^0-9a-fA-F]", "", str(src.get("color") or ""))[:6]
    if len(col) == 6:
        sc["highlight_color"] = col
    try:
        fw = float(src.get("fw", 1.0))
        sc["field_w"] = max(0.3, min(1.0, fw))
    except (TypeError, ValueError):
        pass
    if "upper" in src:
        sc["uppercase"] = str(src.get("upper")) in ("1", "true", "True")
    return sc


def _safe_filename(name):
    n = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", str(name or "")).strip(" .")[:80]
    return n


def _unique_name(folder, base, ext=".mp4", skip=None):
    n, k = base, 2
    while (folder / (n + ext)).exists() and (folder / (n + ext)) != skip:
        n, k = f"{base}-{k}", k + 1
    return n + ext


@app.post("/api/clips/rename")
def api_clip_rename():
    data = request.get_json(silent=True) or {}
    vid, fname, name = str(data.get("vid", "")), str(data.get("file", "")), str(data.get("name", "")).strip()
    folder = (Path(build_cfg()["output_dir"]).resolve() / vid)
    path = (folder / fname).resolve()
    safe = _safe_filename(name)
    if not re.fullmatch(r"[\w-]+", vid) or folder not in path.parents or not path.is_file() or not safe:
        return jsonify(error="Klip se nenašel nebo je název prázdný."), 400
    new = _unique_name(folder, safe, skip=path)
    with _cap_lock:
        meta_path = folder / "clips.json"
        m = json.loads(meta_path.read_text(encoding="utf-8"))
        for c in m.get("clips", []):
            if c.get("file") == fname:
                path.rename(folder / new)
                c["file"], c["title"] = new, name
        meta_path.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
    return jsonify(ok=True, file=new)


@app.post("/api/captions/apply")
def api_captions_apply():
    """Vypálí titulky do kopie klipu na vybrané svislé poloze."""
    data = request.get_json(silent=True) or {}
    vid, fname = str(data.get("vid", "")), str(data.get("file", ""))
    folder = (Path(build_cfg()["output_dir"]).resolve() / vid)
    path = (folder / fname).resolve()
    if not re.fullmatch(r"[\w-]+", vid) or folder not in path.parents or not path.is_file():
        return jsonify(error="Klip se nenašel."), 404
    meta_path = folder / "clips.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    clip = next((c for c in meta.get("clips", []) if c.get("file") == fname), None)
    if not clip or not clip.get("cwords"):
        return jsonify(error="Tenhle klip vznikl ve starší verzi a nemá uložená slova, titulky jde přidat jen u nových klipů."), 400
    try:
        y = max(0.0, min(1.0, float(data.get("y", 0.8))))
    except (TypeError, ValueError):
        y = 0.8
    try:
        x = max(0.0, min(1.0, float(data.get("x", 0.5))))
    except (TypeError, ValueError):
        x = 0.5
    sc = _caption_style(data)
    key = f"{vid}/{fname}"
    if cap_jobs.get(key, {}).get("status") == "running":
        return jsonify(error="Titulky se už vytvářejí."), 409
    new_title = str(data.get("name", "")).strip()[:100]
    safe = _safe_filename(new_title)
    out_name = _unique_name(folder, safe) if safe else path.stem + "-titulky.mp4"
    if safe and out_name == fname:
        out_name = _unique_name(folder, safe + "-titulky")
    cap_jobs[key] = {"status": "running", "pct": 0}
    encoder = build_cfg().get("encoder", "cpu")

    def run():
        import renderer
        try:
            renderer.burn_captions(path, clip["cwords"], sc, y, folder / out_name, encoder,
                                   lambda f: cap_jobs[key].update(pct=int(f * 100)), x)
            with _cap_lock:
                m = json.loads(meta_path.read_text(encoding="utf-8"))
                for c in m.get("clips", []):
                    if c.get("file") == fname:
                        c["file_cap"] = out_name
                        if new_title:
                            c["title"] = new_title
                meta_path.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
            cap_jobs[key] = {"status": "done", "pct": 100, "file": out_name}
        except Exception as e:  # noqa: BLE001
            cap_jobs[key] = {"status": "error", "error": str(e)[:300]}

    threading.Thread(target=run, daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/captions/status")
def api_captions_status():
    return jsonify(cap_jobs.get(f"{request.args.get('vid', '')}/{request.args.get('file', '')}") or {"status": "none"})


@app.get("/api/caption-preview")
def api_caption_preview():
    """Náhled stylu titulků. transparent=1: průhledné pozadí (pro vložení přes video), jinak tmavé pozadí."""
    import cv2
    import numpy as np
    import renderer
    q = request.args
    sc = _caption_style(q)
    n = 1 if sc["style"] == "word" else sc["words_per_line"]
    words = (["Tohle", "je", "ukázka", "titulků", "a", "další", "slova"] + ["…"] * 8)[:n]
    premul, inv = renderer.render_caption([w.upper() if sc["uppercase"] else w for w in words], min(1, len(words) - 1), sc,
                                          2 if len(words) > 3 and sc.get("emphasis", True) and sc["style"] != "word" else None)
    h = premul.shape[0]
    if q.get("transparent") == "1":
        alpha = (255 - inv.astype(np.int32)).clip(0, 255)
        rgb = np.where(alpha > 0, premul.astype(np.int32) // np.maximum(alpha, 1), 0).clip(0, 255).astype(np.uint8)
        frame = np.zeros((h, premul.shape[1], 4), np.uint8)
        frame[..., :3] = rgb
        frame[..., 3] = alpha[..., 0].astype(np.uint8)
    else:
        frame = np.full((h + 40, renderer.OUT_W, 3), 24, np.uint8)
        renderer.blend_at(frame, premul, inv, 20)
    ok, buf = cv2.imencode(".png", frame)
    return app.response_class(buf.tobytes(), mimetype="image/png")


@app.get("/api/report")
def api_report():
    """Zip pro hlášení chyb: protokoly, průběh úloh a nastavení bez klíčů."""
    import io
    import zipfile
    secret = ("api_key", "gemini_key", "yt_client", "yt_token")
    info = {"verze": app_version(), "systém": platform.platform(), "python": sys.version.split()[0],
            "nastavení": {k: v for k, v in load_settings().items() if k not in secret}}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("info.json", json.dumps(info, ensure_ascii=False, indent=2))
        for name in ("app.log", "selftest.log"):
            p = DATA / name
            if p.exists():
                z.writestr(name, p.read_text(encoding="utf-8", errors="replace")[-200_000:])
        z.writestr("ulohy.json", json.dumps(
            [{k: j.get(k) for k in ("title", "kind", "status", "stage", "error", "log")} for j in jobs.values()],
            ensure_ascii=False, indent=2))
    return app.response_class(buf.getvalue(), mimetype="application/zip",
                              headers={"Content-Disposition": "attachment; filename=hlaseni-chyby.zip"})


def _public_job(j):
    d = {k: v for k, v in j.items() if k not in _HIDDEN_JOB_KEYS}
    d["log"] = j["log"][-12:]
    d["parts"] = len(j.get("prompts") or [])
    d["stopping"] = bool(j.get("cancel")) and j["status"] == "running"
    d["mark_count"] = len(j.get("marks") or []) + len(j.get("ranges") or []) + len(j.get("pending") or [])
    base = j.get("clock0") or j.get("t0") or 0
    reqs = [{"from": int(r["ws"] - base), "to": int(r["we"] - base), "done": bool(r.get("done"))} for r in (j.get("pending") or [])]
    reqs += [{"from": int(a - base), "to": int(b - base), "done": False} for a, b in (j.get("ranges") or [])]
    d["requests"] = reqs[-30:]
    d["marks"] = d["ranges"] = d["pending"] = d["pieces"] = None
    if j.get("kind") == "live" and j.get("t0"):
        base = j.get("clock0") or j["t0"]
        d["rec_s"] = int(time.time() - base)
        d["rec_start_s"] = max(0, int(j["t0"] - base))
        d["clock_mode"] = j.get("clock_mode", "recording")
        d.pop("clock0", None)
    return d


@app.get("/")
def index():
    return send_from_directory(UI_DIR, "index.html")


# velké seznamy (kanály, uložená videa, streameři) mají vlastní endpointy, ať se neposílají při každém dotazu na stav
_STATE_HIDDEN_SETTINGS = ("api_key", "gemini_key", "yt_client", "yt_token", "ytchannels", "ytlater", "streamers", "ytwatch")


@app.get("/api/state")
def api_state():
    s = load_settings()
    cfg = build_cfg()
    return jsonify({
        "has_api_key": has_api_key(),
        "selection_mode": cfg["selection_mode"],
        "jobs": [_public_job(jobs[i]) for i in reversed(job_order) if i in jobs],
        "channels": load_channels(),
        "settings": {k: v for k, v in s.items() if k not in _STATE_HIDDEN_SETTINGS},
        "has_gemini_key": bool(s.get("gemini_key")),
        "output_dir": cfg["output_dir"], "default_output_dir": str(DATA / "Klipy"),
        "yt_client": bool(s.get("yt_client")), "yt_connected": bool(s.get("yt_token")),
        "defaults": cfg,
    })


def _clean_live_leftovers():
    """Smaže nahrávky streamů starší než 14 dní (do té doby jdou znovu otevřít v záložce Sledování streamu)."""
    try:
        for f in (DATA / "live").glob("*"):
            if f.is_file() and time.time() - f.stat().st_mtime > 14 * 86400:
                f.unlink(missing_ok=True)
    except OSError:
        pass


def parse_time(v):
    """„1:23:10“, „83:10“, „75“ -> sekundy; None při chybě."""
    v = str(v or "").strip()
    if not v:
        return None
    try:
        parts = [float(x) for x in v.split(":")]
    except ValueError:
        return None
    if not 1 <= len(parts) <= 3 or any(x < 0 for x in parts):
        return None
    out = 0.0
    for x in parts:
        out = out * 60 + x
    return out


LIVE_RE = re.compile(r"^https?://([\w-]+\.)?(twitch\.tv|kick\.com)/", re.I)


_dispatch_lock = threading.Lock()


def _cut_range(job, ws, we, out_dir, tag):
    """Vystřihne z nahraných částí úsek (wall-clock ws–we); když zasahuje do dvou částí, spojí je."""
    from platform_utils import ffmpeg_path, hidden_subprocess_kwargs
    pieces = []
    for n, p in enumerate(job["pieces"]):
        lo, hi = max(ws, p["start"]), min(we, p["end"])
        if hi - lo < 1:
            continue
        out = Path(out_dir) / f"{tag}-{n}.mkv"
        subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-ss", f"{max(0.0, lo - p['start']):.2f}", "-i", p["path"],
                        "-t", f"{hi - lo:.2f}", "-c", "copy", str(out)], check=True, **hidden_subprocess_kwargs())
        pieces.append(out)
    if not pieces:
        return None
    if len(pieces) == 1:
        return pieces[0]
    lst = Path(out_dir) / f"{tag}.txt"
    lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in pieces), encoding="utf-8")
    out = Path(out_dir) / f"{tag}-join.mkv"
    subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(out)],
                   check=True, **hidden_subprocess_kwargs())
    for p in pieces:
        p.unlink(missing_ok=True)
    lst.unlink(missing_ok=True)
    return out


def dispatch_manual(job, title, sess):
    """Z nahraných částí vyrobí klipy pro zadané úseky, jakmile je úsek celý nahraný."""
    with _dispatch_lock:
        if not job["pieces"]:
            return
        have_to = max(p["end"] for p in job["pieces"])
        for req in job["pending"]:
            if req.get("done") or not (req["we"] <= have_to + 1 or job.get("finished")):
                continue
            req["done"] = True
            try:
                (DATA / "live").mkdir(parents=True, exist_ok=True)
                path = _cut_range(job, req["ws"], req["we"], DATA / "live", f"{sess}-cut{int(req['ws'])}")
            except Exception as e:  # noqa: BLE001
                job["log"].append(f"Střih úseku selhal: {e}")
                continue
            if not path:
                job["log"].append("Úsek nebyl v nahrávce.")
                continue
            rel = req["ws"] - (job.get("clock0") or job["t0"] or req["ws"])
            add_job(str(path), title=f"{title} ({_hms(rel)})", source="živě", live=True, whole_clip=True,
                    local_id=f"live-{sess}-{int(req['ws'])}", stream_url=job["url"], layout=job.get("layout"))
            job["log"].append(f"Úsek {_hms(rel)} se zpracovává.")


# ----------------------------------------------------------------- nahrávky streamů (zpětné otevření)
def _rec_path(name):
    d = (DATA / "live").resolve()
    p = (d / name).resolve()
    if p.parent != d or p.suffix != ".mkv" or not p.is_file():
        abort(404)
    return p


def _rec_duration(p):
    try:
        from platform_utils import ffmpeg_path, hidden_subprocess_kwargs
        out = subprocess.run([ffmpeg_path(), "-i", str(p)], capture_output=True, text=True, **hidden_subprocess_kwargs()).stderr
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", out)
        return int(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))) if m else 0
    except Exception:  # noqa: BLE001
        return 0


_dur_cache = {}


def _rec_dur_cached(p):
    key = (str(p), p.stat().st_mtime, p.stat().st_size)
    if key not in _dur_cache:
        _dur_cache[key] = _rec_duration(p)
    return _dur_cache[key]


def _rec_meta(p):
    try:
        return json.loads(Path(str(p) + ".json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _rec_parts(sess):
    """Části jedné nahrávky streamu (sess-001.mkv, sess-002.mkv…) s jejich začátky na společné časové ose."""
    if not re.fullmatch(r"[\w]+", sess):
        abort(404)
    d = DATA / "live"
    files = sorted(d.glob(f"{sess}-[0-9][0-9][0-9].mkv")) if d.is_dir() else []
    if not files:
        abort(404)
    parts, off = [], 0
    for f in files:
        dur = _rec_dur_cached(f)
        parts.append({"name": f.name, "path": f, "dur": dur, "off": off})
        off += dur
    return parts, off


@app.get("/api/recordings")
def api_recordings():
    d = DATA / "live"
    groups = {}
    for f in (d.glob("*.mkv") if d.is_dir() else []):
        m = re.fullmatch(r"(\w+)-(\d{3})", f.stem)
        if m:
            groups.setdefault(m.group(1), []).append(f)
    out = []
    for sess, files in groups.items():
        files.sort()
        meta = _rec_meta(files[0])
        parts, total = _rec_parts(sess)
        out.append({"id": sess, "title": re.sub(r"^\s*Živě:\s*", "", meta.get("title") or sess), "total": total,
                    "parts": [{"name": p["name"], "dur": p["dur"], "off": p["off"]} for p in parts],
                    "bytes": sum(f.stat().st_size for f in files), "at": meta.get("started") or files[0].stat().st_mtime,
                    "url": meta.get("url", "")})
    out.sort(key=lambda x: -x["at"])
    return jsonify(out)


@app.post("/api/recordings/<name>/open")
def api_recording_open(name):
    """Připraví nahrávku k přehrání (přebalení do mp4 bez překódování, provede se jen jednou)."""
    p = _rec_path(name)
    view = DATA / "live" / "_view"
    view.mkdir(parents=True, exist_ok=True)
    mp4 = view / (p.stem + ".mp4")
    if not mp4.exists():
        from platform_utils import ffmpeg_path, hidden_subprocess_kwargs
        tmp = mp4.with_suffix(".part.mp4")
        r = subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-i", str(p), "-c", "copy", "-movflags", "+faststart", str(tmp)],
                           capture_output=True, **hidden_subprocess_kwargs())
        if r.returncode != 0:
            tmp.unlink(missing_ok=True)
            return jsonify(error="Nahrávku se nepodařilo otevřít."), 500
        tmp.replace(mp4)
    return jsonify(url=f"/api/recordings/{p.stem}/video.mp4", duration=_rec_duration(p))


@app.get("/api/recordings/<stem>/video.mp4")
def api_recording_video(stem):
    d = (DATA / "live" / "_view").resolve()
    p = (d / (stem + ".mp4")).resolve()
    if p.parent != d or not p.is_file():
        abort(404)
    return send_file(p, mimetype="video/mp4", conditional=True)


@app.post("/api/recordings/<sess>/clip")
def api_recording_clip(sess):
    """Z nahrávky (i přes hranici částí) vystřihne úsek od–do a vyrobí z něj klip (volitelně s vlastním názvem)."""
    parts, total = _rec_parts(sess)
    body = request.get_json(silent=True) or {}
    a, b = parse_time(body.get("from")), parse_time(body.get("to"))
    if a is None or b is None or b - a < 3:
        return jsonify(error="Zadej čas od a do, úsek musí mít aspoň 3 sekundy."), 400
    if b - a > 300:
        return jsonify(error="Úsek může mít nejvýš 5 minut."), 400
    from platform_utils import ffmpeg_path, hidden_subprocess_kwargs
    live_dir = DATA / "live"
    cuts = []
    for n, p in enumerate(parts):
        lo, hi = max(a, p["off"]), min(b, p["off"] + p["dur"])
        if hi - lo < 1:
            continue
        out = live_dir / f"{sess}-cut{int(a)}-{n}.mkv"
        subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-ss", f"{lo - p['off']:.2f}", "-i", str(p["path"]), "-t", f"{hi - lo:.2f}",
                        "-c", "copy", str(out)], check=True, **hidden_subprocess_kwargs())
        cuts.append(out)
    if not cuts:
        return jsonify(error="V nahrávce tenhle úsek není."), 400
    if len(cuts) > 1:
        lst = live_dir / f"{sess}-cut{int(a)}.txt"
        lst.write_text("".join(f"file '{c.as_posix()}'\n" for c in cuts), encoding="utf-8")
        joined = live_dir / f"{sess}-cut{int(a)}-join.mkv"
        subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)],
                       check=True, **hidden_subprocess_kwargs())
        for c in cuts:
            c.unlink(missing_ok=True)
        lst.unlink(missing_ok=True)
        path = joined
    else:
        path = cuts[0]
    meta = _rec_meta(parts[0]["path"])
    sname = re.sub(r"^\s*Živě:\s*", "", meta.get("title") or sess)
    title = str(body.get("name", "")).strip()[:100] or f"{sname} ({_hms(a)})"
    job = add_job(str(path), title=title, source="nahrávka", live=True, whole_clip=True, stream_url=meta.get("url", ""),
                  layout=body.get("layout") if body.get("layout") in ("speaker", "split", "stream") else None)
    return jsonify(_public_job(job))


@app.post("/api/recordings/<sess>/auto")
def api_recording_auto(sess):
    """Z celé nahrávky (všech částí) vybere nejlepší momenty automaticky (znovu)."""
    parts, _ = _rec_parts(sess)
    for n, p in enumerate(parts, 1):
        meta = _rec_meta(p["path"])
        add_job(str(p["path"]), title=f"{meta.get('title') or 'Živě: ' + sess} (část {n})", source="nahrávka", live=True,
                keep_recording=True, stream_url=meta.get("url", ""))
    return jsonify(ok=True, parts=len(parts))


@app.post("/api/recordings/<sess>/delete")
def api_recording_delete(sess):
    parts, _ = _rec_parts(sess)
    if _storage_busy():
        return jsonify(error="Právě se zpracovává video. Počkejte, až úlohy doběhnou."), 409
    for p in parts:
        for x in (p["path"], Path(str(p["path"]) + ".json"), DATA / "live" / "_view" / (p["path"].stem + ".mp4")):
            x.unlink(missing_ok=True)
    return jsonify(ok=True)


# ----------------------------------------------------------------- YouTube bez reklam (vlastní přehrávač)
_ytw_locks = {}
_ytw = {}      # id videa -> {"at", "title", "formats": {fid: {...}}, "allowed": set()}


def _ytw_codec(vc):
    vc = str(vc or "")
    return "h264" if vc.startswith("avc1") else "vp9" if vc.startswith(("vp9", "vp09")) else "av1" if vc.startswith("av01") else "other"


def _ytw_extract(url, vid=None):
    """Rychlá cesta (klient bez nutnosti řešit n-sig přes JS) a při nezdaru běžná extrakce."""
    if "youtu" in url:
        try:
            r = _ytw_extract_do(url, vid, {"player_client": ["android_vr"], "skip": ["translated_subs", "webpage", "configs"]})
            hs = [f.get("h", 0) for f in r["formats"].values()]
            if r.get("live") or (hs and max(hs) >= 1080):
                return r
        except Exception:
            pass
    return _ytw_extract_do(url, vid, {"skip": ["translated_subs"]})


def _ytw_pick_sb(sbs):
    """Z náhledových sad vybere nejmenší s šířkou aspoň 160 px (jinak největší)."""
    if not sbs:
        return None
    ok = [x for x in sbs if x["w"] >= 160]
    return min(ok, key=lambda x: x["w"]) if ok else max(sbs, key=lambda x: x["w"])


def _ytw_extract_do(url, vid, yargs):
    import yt_dlp
    from downloader import _base_opts
    opts = _base_opts() | {"skip_download": True, "noplaylist": True, "retries": 2, "extractor_retries": 1, "socket_timeout": 15,
                           "extractor_args": {"youtube": yargs}}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    best = {}
    vids = {}
    auds = []
    sbs = []
    for f in info.get("formats") or []:
        if f.get("fragments") and (str(f.get("format_id", "")).startswith("sb") or f.get("ext") == "mhtml"):
            try:
                fr = [x["url"] for x in f["fragments"] if x.get("url")]
                if fr and f.get("rows") and f.get("columns"):
                    per = float(f["fragments"][0].get("duration") or 0) / (int(f["rows"]) * int(f["columns"]))
                    if per > 0:
                        sbs.append({"w": int(f.get("width") or 0), "h": int(f.get("height") or 0), "rows": int(f["rows"]), "cols": int(f["columns"]), "per": per, "frags": fr})
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                pass
            continue
        if not f.get("url"):
            continue
        vc, ac = f.get("vcodec"), f.get("acodec")
        has_v, has_a = vc not in (None, "none"), ac not in (None, "none")
        h = int(f.get("height") or 0)
        proto = "hls" if str(f.get("protocol", "")).startswith("m3u8") else "http"
        if has_v and has_a:
            score = ((f.get("fps") or 0) >= 50, str(vc).startswith("avc1"), proto == "http", f.get("tbr") or 0)
            if h and (h not in best or score > best[h][0]):
                best[h] = (score, f, proto)
        elif has_v and h and proto == "http":
            rank = 2 if str(vc).startswith("avc1") else 1 if str(vc).startswith("vp") else 0
            score = ((f.get("fps") or 0) >= 50, rank, f.get("tbr") or 0)
            if h not in vids or score > vids[h][0]:
                vids[h] = (score, f)
        elif has_a and not has_v and proto == "http":
            auds.append(((str(ac).startswith("mp4a"), f.get("abr") or f.get("tbr") or 0), f))
    formats = {f"{h}p": {"url": f["url"], "headers": f.get("http_headers") or {}, "proto": proto, "h": h, "fps": int(f.get("fps") or 0), "codec": _ytw_codec(f.get("vcodec")), "vc": str(f.get("vcodec") or ""), "ext": f.get("ext") or "mp4", "w": int(f.get("width") or 0), "tbr": int(f.get("tbr") or 0)}
               for h, (_s, f, proto) in best.items()}
    if auds:
        af = max(auds, key=lambda x: x[0])[1]
        for h, (_s, f) in vids.items():       # vyšší kvality: obraz a zvuk zvlášť, spojí je přehrávač
            if f"{h}p" in formats and h <= 720 and formats[f"{h}p"].get("fps", 0) >= int(f.get("fps") or 0):
                continue            # složený proud stačí (stejné nebo vyšší fps)
            formats[f"{h}p"] = {"url": f["url"], "headers": f.get("http_headers") or {}, "proto": "http", "h": h, "fps": int(f.get("fps") or 0), "codec": _ytw_codec(f.get("vcodec")), "vc": str(f.get("vcodec") or ""), "ext": f.get("ext") or "mp4",
                                "w": int(f.get("width") or 0), "tbr": int(f.get("tbr") or 0),
                                "aurl": af["url"], "aheaders": af.get("http_headers") or {}}
    live = bool(info.get("is_live"))
    if not formats and info.get("url"):      # živé vysílání: jeden hlavní proud
        formats["auto"] = {"url": info["url"], "headers": info.get("http_headers") or {}, "proto": "hls", "h": 0}
    return {"id": vid or info.get("id"), "title": info.get("title") or "", "channel": info.get("uploader") or info.get("channel") or "",
            "duration": info.get("duration") or 0, "live": live, "formats": formats, "at": time.time(), "allowed": set(),
            "thumb": info.get("thumbnail") or "", "src": url, "sb": _ytw_pick_sb(sbs), "sbtry": bool(sbs)}


_ytw_alias = {}          # id záznamu (Kick, Twitch…) -> původní odkaz


def _ytw_alias_id(url):
    import hashlib
    vid = "x" + hashlib.sha1(url.encode()).hexdigest()[:12]
    _ytw_alias[vid] = url
    return vid


@app.get("/api/ytw/search")
def api_ytw_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify(error="Napiš hledaný text nebo vlož odkaz."), 400
    try:
        if YT_RE.match(q):
            d = _ytw_extract(q)
            _ytw[d["id"]] = d
            return jsonify(results=[{"id": d["id"], "title": d["title"], "channel": d["channel"], "duration": d["duration"],
                                     "thumb": f"https://i.ytimg.com/vi/{d['id']}/mqdefault.jpg"}])
        if re.match(r"https?://", q):          # záznam streamu z Kicku, Twitche a dalších stránek
            vid = _ytw_alias_id(q)
            d = _ytw[vid] = _ytw_extract(q, vid)
            return jsonify(results=[{"id": vid, "title": d["title"], "channel": d["channel"], "duration": d["duration"],
                                     "thumb": d.get("thumb") or ""}])
        import yt_dlp
        from downloader import _base_opts
        with yt_dlp.YoutubeDL(_base_opts() | {"skip_download": True, "extract_flat": True}) as ydl:
            info = ydl.extract_info(f"ytsearch10:{q}", download=False)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Hledání se nepovedlo: {str(e)[:160]}"), 502
    res = [{"id": e["id"], "title": e.get("title") or "", "channel": e.get("uploader") or e.get("channel") or "",
            "duration": e.get("duration") or 0, "thumb": f"https://i.ytimg.com/vi/{e['id']}/mqdefault.jpg"}
           for e in (info.get("entries") or []) if e and e.get("id") and "/shorts/" not in str(e.get("url") or "")
           and not (e.get("duration") and e["duration"] <= 61 and "#short" in str(e.get("title") or "").lower())]
    return jsonify(results=res)


YT_CHAN_RE = re.compile(r"^(?:https?://)?(?:www\.|m\.)?youtube\.com/(?:@[\w.\-%]+|channel/[\w-]+|c/[\w.\-%]+|user/[\w.\-%]+)")
_ytch = {"at": 0.0, "busy": False, "latest": {}}      # url kanálu -> poslední id videí


def _ytch_url(u):
    u = u.strip()
    if u.startswith("@"):
        u = "https://www.youtube.com/" + u
    if not u.startswith("http"):
        u = "https://" + u
    u = u.split("?")[0].rstrip("/")
    for tail in ("/videos", "/featured", "/streams", "/shorts", "/live"):
        if u.endswith(tail):
            u = u[: -len(tail)]
    return u


def _ytch_fetch(url, n=12):
    import yt_dlp
    from downloader import _base_opts
    with yt_dlp.YoutubeDL(_base_opts() | {"skip_download": True, "extract_flat": True, "playlistend": n}) as ydl:
        info = ydl.extract_info(url + "/videos", download=False)
    ents = [e for e in (info.get("entries") or []) if e and e.get("id")]
    name = info.get("uploader") or info.get("channel") or info.get("title") or ""
    name = re.sub(r"\s*-\s*Videos$", "", name)
    th = info.get("thumbnails") or []
    av = next((t for t in th if "avatar" in str(t.get("id", "")) and t.get("url")), None)
    if not av:      # jinak čtvercový obrázek
        av = next((t for t in th if t.get("url") and t.get("width") and t.get("width") == t.get("height")), None)
    return name, ents, (av or {}).get("url", ""), info.get("channel_id") or info.get("id") or ""


def _ytch_refresh(urls):
    """Kontrola nových videí: levně přes RSS, yt-dlp jen pro pár kanálů bez loga (aby šlo sledovat i stovky kanálů)."""
    from concurrent.futures import ThreadPoolExecutor
    try:
        chans = {x["url"]: x for x in (load_settings().get("ytchannels") or [])}

        def rss(u):
            ch = chans.get(u)
            if not ch or not ch.get("cid"):
                return u, None
            try:
                return u, [v["id"] for v in _ytfeed_one(ch)]
            except Exception:  # noqa: BLE001
                return u, None
        with ThreadPoolExecutor(max_workers=12) as ex:
            res = list(ex.map(rss, urls))
        for u, ids in res:
            if ids is not None:
                _ytch["latest"][u] = ids
        budget = 8
        for u, ids in res:
            ch = chans.get(u)
            if not ch or budget <= 0 or (ids is not None and ch.get("avatar")):
                continue
            budget -= 1
            try:
                _n, ents, av, cid = _ytch_fetch(u, 8)
                if ids is None:
                    _ytch["latest"][u] = [e["id"] for e in ents]
                st = load_settings()
                for x in st.get("ytchannels") or []:       # synchronizace loga a názvu s originálem
                    if x.get("url") == u:
                        x["avatar"] = av or x.get("avatar", ""); x["name"] = _n or x["name"]; x["cid"] = cid or x.get("cid", "")
                        save_settings(st)
            except Exception:  # noqa: BLE001
                pass
        st = load_settings()
        changed = False
        for x in st.get("ytchannels") or []:
            if x.get("init") and _ytch["latest"].get(x["url"]) is not None:
                x["seen"] = list(_ytch["latest"][x["url"]]); x.pop("init", None); changed = True
        if changed:
            save_settings(st)
        _ytch["at"] = time.time()
    finally:
        _ytch["busy"] = False


_ytlive = {"at": 0.0, "busy": False, "live": {}}


def _yt_is_live(url):
    """Lehká kontrola, jestli kanál právě vysílá živě (stránka /live odkazuje na běžící vysílání)."""
    try:
        req = urllib.request.Request(url.rstrip("/") + "/live", headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US,en;q=0.9",
                                                                       "Cookie": "CONSENT=YES+1; SOCS=CAI"})
        with urllib.request.urlopen(req, timeout=8) as r:
            html = r.read(1_500_000).decode("utf-8", "ignore")
        m = re.search(r'<link rel="canonical" href="https://www\.youtube\.com/watch\?v=', html)
        return bool(m and re.search(r'"isLiveNow":\s*true|"isLive":\s*true', html))
    except Exception:  # noqa: BLE001
        return False


def _ytlive_refresh(urls):
    from concurrent.futures import ThreadPoolExecutor
    try:
        # u velkého počtu kanálů se každé kolo zkontroluje jen část (střídavě), ať to zbytečně nezatěžuje
        n = len(urls)
        batch = urls if n <= 60 else [urls[(_ytlive.get("pos", 0) + i) % n] for i in range(60)]
        _ytlive["pos"] = (_ytlive.get("pos", 0) + 60) % max(n, 1)
        with ThreadPoolExecutor(max_workers=6) as ex:
            res = list(ex.map(_yt_is_live, batch))
        _ytlive["live"] = {u: v for u, v in _ytlive["live"].items() if u in urls and u not in batch} | dict(zip(batch, res))
        _ytlive["at"] = time.time()
    finally:
        _ytlive["busy"] = False


@app.get("/api/ytw/channels")
def api_ytw_channels():
    lst = load_settings().get("ytchannels") or []
    urls = [x["url"] for x in lst]
    if urls and not _ytlive["busy"] and time.time() - _ytlive["at"] > 120:
        _ytlive["busy"] = True
        threading.Thread(target=_ytlive_refresh, args=(urls,), daemon=True).start()
    if urls and not _ytch["busy"] and time.time() - _ytch["at"] > 600:
        _ytch["busy"] = True
        threading.Thread(target=_ytch_refresh, args=(urls,), daemon=True).start()
    out = []
    for x in lst:
        latest = _ytch["latest"].get(x["url"])
        seen = set(x.get("seen") or [])
        new = len([i for i in latest if i not in seen]) if latest is not None else 0
        out.append({"name": x["name"], "url": x["url"], "new": new, "avatar": x.get("avatar", ""),
                    "live": bool(_ytlive["live"].get(x["url"])), "lc": _ytlive["at"] > 0})
    return jsonify(out)


@app.post("/api/ytw/channels")
def api_ytw_channels_add():
    url = str((request.get_json(silent=True) or {}).get("url", "")).strip()
    if not (url.startswith("@") or YT_CHAN_RE.match(url)):
        return jsonify(error="Vlož odkaz na YouTube kanál (např. youtube.com/@jmeno) nebo @jmeno."), 400
    url = _ytch_url(url)
    try:
        name, ents, av, cid = _ytch_fetch(url)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Kanál se nepodařilo načíst: {str(e)[:160]}"), 502
    s = load_settings()
    lst = [x for x in (s.get("ytchannels") or []) if x.get("url") != url]
    lst.append({"name": name or url.rsplit("/", 1)[-1], "url": url, "avatar": av, "cid": cid, "seen": [e["id"] for e in ents]})
    s["ytchannels"] = lst[-400:]
    save_settings(s)
    _ytch["latest"][url] = [e["id"] for e in ents]
    _ytfeed["at"] = 0.0
    return jsonify(ok=True)


@app.delete("/api/ytw/channels")
def api_ytw_channels_del():
    url = str((request.get_json(silent=True) or {}).get("url", ""))
    s = load_settings()
    s["ytchannels"] = [x for x in (s.get("ytchannels") or []) if x.get("url") != url]
    save_settings(s)
    return jsonify(ok=True)


@app.get("/api/ytw/channels/videos")
def api_ytw_channel_videos():
    url = request.args.get("url", "")
    s = load_settings()
    ch = next((x for x in (s.get("ytchannels") or []) if x.get("url") == url), None)
    if not ch:
        abort(404)
    try:
        _n, ents, _av, _cid = _ytch_fetch(url)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Videa kanálu se nepodařilo načíst: {str(e)[:160]}"), 502
    old = set(ch.get("seen") or [])
    ch["seen"] = [e["id"] for e in ents]
    save_settings(s)
    _ytch["latest"][url] = ch["seen"]
    return jsonify(name=ch["name"], results=[{"id": e["id"], "title": e.get("title") or "", "channel": ch["name"],
                                              "duration": e.get("duration") or 0, "new": e["id"] not in old,
                                              "thumb": f"https://i.ytimg.com/vi/{e['id']}/mqdefault.jpg"} for e in ents])


_ytfeed = {"at": 0.0, "items": [], "failed": 0, "busy": False}
_ytfeed_cache = {}


def _ytfeed_one(ch):
    """Poslední videa kanálu z veřejného RSS (s časem vydání)."""
    import xml.etree.ElementTree as ET
    cid = ch.get("cid")
    if not cid:
        return []
    ns = {"a": "http://www.w3.org/2005/Atom", "y": "http://www.youtube.com/xml/schemas/2015"}
    req = urllib.request.Request(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=12) as r:
        root = ET.fromstring(r.read())
    seen = set(ch.get("seen") or [])
    init = bool(ch.get("init"))          # právě importovaný kanál: dosavadní videa se berou jako vidělá
    out = []
    for e in root.findall("a:entry", ns):
        vid = (e.findtext("y:videoId", "", ns) or "").strip()
        if not vid:
            continue
        link = next((l.get("href", "") for l in e.findall("a:link", ns)), "")
        if "/shorts/" in link:            # žádná shorts videa
            continue
        try:
            ts = datetime.datetime.fromisoformat(e.findtext("a:published", "", ns).replace("Z", "+00:00")).timestamp()
        except Exception:  # noqa: BLE001
            ts = 0
        out.append({"id": vid, "title": e.findtext("a:title", "", ns) or "", "channel": ch["name"], "avatar": ch.get("avatar", ""),
                    "published": ts, "new": (vid not in seen) and not init, "duration": 0,
                    "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"})
    return out


def _yt_is_done(t, d):
    return bool(d) and (t >= d * 0.9 or d - t <= 30)


@app.get("/api/ytw/watch")
def api_ytw_watch():
    return jsonify(load_settings().get("ytwatch") or {})


@app.post("/api/ytw/watch")
def api_ytw_watch_set():
    """Průběh sledování: {items:[{id,t,d}]} nebo {id, done:true/false}. Zhlédnutá videa se nenabízejí v přehledu."""
    body = request.get_json(silent=True) or {}
    items = body.get("items") or [body]
    st = load_settings()
    w = st.get("ytwatch") or {}
    for it in items[:500]:
        vid = str(it.get("id", ""))
        if not re.fullmatch(r"[\w-]{6,20}", vid):
            continue
        try:
            t, d = float(it.get("t") or 0), float(it.get("d") or 0)
        except (TypeError, ValueError):
            continue
        if it.get("done") is True:
            old = w.get(vid) or {}
            d = d or old.get("d") or 0
            w[vid] = {"t": int(d), "d": int(d), "done": True, "at": time.time()}
        elif it.get("done") is False:
            w.pop(vid, None)
        elif t >= 10 and d > 0:
            w[vid] = {"t": int(t), "d": int(d), "done": _yt_is_done(t, d), "at": time.time()}
    if len(w) > 4000:
        for k in sorted(w, key=lambda k: w[k].get("at", 0))[: len(w) - 4000]:
            w.pop(k, None)
    st["ytwatch"] = w
    save_settings(st)
    return jsonify(ok=True)


def _ytfeed_refresh(chans):
    from concurrent.futures import ThreadPoolExecutor
    try:
        def one(ch):
            err = None
            for attempt in range(3):             # RSS YouTube občas na chvíli selže
                try:
                    if not ch.get("cid"):        # starší kanály: dohledat id kanálu
                        ch["cid"] = _ytch_fetch(ch["url"], 1)[3]
                        st = load_settings()
                        for x in st.get("ytchannels") or []:
                            if x.get("url") == ch["url"]:
                                x["cid"] = ch["cid"]
                        save_settings(st)
                    res = _ytfeed_one(ch)
                    _ytfeed_cache[ch["url"]] = res
                    return res, False
                except Exception as e:  # noqa: BLE001
                    err = e
                    time.sleep(0.6 * (attempt + 1))
            logging.warning("Kanál %s: načtení videí selhalo: %s", ch.get("name"), err)
            return _ytfeed_cache.get(ch["url"], []), True      # při chybě zůstanou poslední známá videa
        with ThreadPoolExecutor(max_workers=12) as ex:
            out = list(ex.map(one, chans))
        failed = sum(1 for _r, f in out if f)
        # nejnovější videa ze VŠECH kanálů: v každém kole jedno video z každého kanálu (od nejnovějšího), v kole podle data
        ranked = []
        for lst, _f in out:
            for rank, v in enumerate(sorted(lst, key=lambda v: -v["published"])):
                ranked.append((rank, -v["published"], v))
        ranked.sort(key=lambda t: (t[0], t[1]))
        items = [t[2] for t in ranked]
        _ytfeed.update(at=time.time() - (540 if failed else 0), items=items, failed=failed)
        try:
            (DATA / "ytfeed.json").write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        threading.Thread(target=_ytw_prewarm, args=([v["id"] for v in items[:6] if v.get("id")],), daemon=True).start()
    finally:
        _ytfeed["busy"] = False


def _ytw_prewarm(ids):
    """Na pozadí připraví odkazy nejnovějších videí z přehledu, aby se otevřela okamžitě (po dvou naráz)."""
    from concurrent.futures import ThreadPoolExecutor

    def one(vid):
        try:
            with _ytw_locks.setdefault(vid, threading.Lock()):
                d = _ytw.get(vid)
                if not d or time.time() - d["at"] > 3 * 3600:
                    _ytw[vid] = _ytw_extract(f"https://www.youtube.com/watch?v={vid}")
                    _ytw[vid]["id"] = vid
        except Exception:
            pass
    with ThreadPoolExecutor(max_workers=2) as ex:
        list(ex.map(one, ids))
    _ytw_prune()


try:                      # po spuštění aplikace se přehled ukáže hned z posledního uložení
    _ytfeed["items"] = json.loads((DATA / "ytfeed.json").read_text(encoding="utf-8")).get("items", [])
except (OSError, ValueError):
    pass


@app.get("/api/ytw/feed")
def api_ytw_feed():
    """Společný přehled nejnovějších videí ze všech sledovaných kanálů, po 6 na stránku."""
    chans = load_settings().get("ytchannels") or []
    stale = time.time() - _ytfeed["at"] > 600
    if request.args.get("force") or (stale and not _ytfeed["items"]):
        _ytfeed_refresh(chans)                      # poprvé (nebo ručně) se čeká na čerstvá data
    elif stale and not _ytfeed["busy"]:             # jinak se hned ukáže, co je uložené, a obnova běží na pozadí
        _ytfeed["busy"] = True
        threading.Thread(target=_ytfeed_refresh, args=(chans,), daemon=True).start()
    names = {c["name"] for c in chans}
    done = {k for k, x in (load_settings().get("ytwatch") or {}).items() if x.get("done")}
    items = [v for v in _ytfeed["items"] if v["channel"] in names and v["id"] not in done]     # zhlédnutá videa se nenabízejí
    try:
        per = min(48, max(6, int(request.args.get("per", 6))))
    except ValueError:
        per = 6
    pages = max(1, -(-len(items) // per))
    try:
        page = min(max(1, int(request.args.get("page", 1))), pages)
    except ValueError:
        page = 1
    return jsonify(results=items[(page - 1) * per: page * per], page=page, pages=pages, total=len(items), channels=len(chans),
                   failed=_ytfeed.get("failed", 0), refreshing=bool(_ytfeed.get("busy")))


@app.get("/api/ytw/later")
def api_ytw_later():
    return jsonify(load_settings().get("ytlater") or [])


@app.post("/api/ytw/later")
def api_ytw_later_add():
    d = request.get_json(silent=True) or {}
    vid = str(d.get("id", ""))
    if not re.fullmatch(r"[\w-]{6,20}", vid):
        return jsonify(error="Neplatné video."), 400
    st = load_settings()
    lst = [x for x in (st.get("ytlater") or []) if x.get("id") != vid]
    lst.insert(0, {"id": vid, "title": str(d.get("title", ""))[:200], "channel": str(d.get("channel", ""))[:100],
                   "duration": int(d.get("duration") or 0), "avatar": str(d.get("avatar", ""))[:400], "at": time.time()})
    st["ytlater"] = lst[:1000]
    save_settings(st)
    return jsonify(ok=True, count=len(st["ytlater"]))


@app.delete("/api/ytw/later")
def api_ytw_later_del():
    vid = str((request.get_json(silent=True) or {}).get("id", ""))
    st = load_settings()
    st["ytlater"] = [x for x in (st.get("ytlater") or []) if x.get("id") != vid]
    save_settings(st)
    return jsonify(ok=True, count=len(st["ytlater"]))


_yt_fill_busy = {"on": False}


def _yt_fill_titles():
    """Doplní názvy u videí importovaných jen podle ID."""
    try:
        import yt_dlp
        from downloader import _base_opts
        while True:
            todo = [x["id"] for x in (load_settings().get("ytlater") or []) if not x.get("title")][:6]
            if not todo:
                break
            for vid in todo:
                info = None
                try:
                    with yt_dlp.YoutubeDL(_base_opts() | {"skip_download": True, "noplaylist": True}) as y:
                        info = y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
                except Exception:  # noqa: BLE001
                    pass
                st = load_settings()
                for x in st.get("ytlater") or []:
                    if x.get("id") == vid:
                        x["title"] = (info or {}).get("title") or "(video už není dostupné)"
                        x["channel"] = (info or {}).get("uploader") or x.get("channel", "")
                        x["duration"] = int((info or {}).get("duration") or 0)
                save_settings(st)
    finally:
        _yt_fill_busy["on"] = False


def _yt_parse_csv(fname, text):
    import csv
    chans, vids = [], []
    for r in csv.reader(io.StringIO(text.lstrip("\ufeff"))):
        cells = [c.strip() for c in r]
        cid = next((c for c in cells if re.fullmatch(r"UC[\w-]{22}", c)), None)
        if cid:
            title = next((c for c in reversed(cells) if c and c != cid and not c.startswith("http")), "")
            chans.append({"id": cid, "title": title or cid})
        elif cells and re.fullmatch(r"[\w-]{11}", cells[0]):
            vids.append(cells[0])
    name = re.sub(r"[-_ ]*(videos?|videa)?\.csv$", "", os.path.basename(fname), flags=re.I) or fname
    return chans, ([{"name": name, "ids": list(dict.fromkeys(vids))}] if vids else [])


@app.post("/api/ytw/import/parse")
def api_ytw_import_parse():
    """Rozebere soubor z Google Takeout (CSV nebo celý ZIP) a vrátí kanály a seznamy videí k výběru."""
    data = request.get_data(cache=False)
    if len(data) > 40 * 1024 * 1024:
        return jsonify(error="Soubor je příliš velký."), 413
    fname = request.headers.get("X-Filename", "soubor.csv")
    try:
        from urllib.parse import unquote
        fname = unquote(fname)
    except Exception:  # noqa: BLE001
        pass
    files = []
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for n in zf.namelist():
                    if n.lower().endswith(".csv"):
                        files.append((n, zf.read(n).decode("utf-8", "replace")))
        except zipfile.BadZipFile:
            return jsonify(error="ZIP se nepodařilo otevřít."), 400
    else:
        files.append((fname, data.decode("utf-8", "replace")))
    chans, lists = {}, []
    for n, t in files:
        c, p = _yt_parse_csv(n, t)
        for x in c:
            chans.setdefault(x["id"], x)
        lists += p
    have = {x.get("cid") for x in (load_settings().get("ytchannels") or [])}
    return jsonify(channels=[dict(x, have=x["id"] in have) for x in chans.values()], playlists=lists)


@app.post("/api/ytw/import")
def api_ytw_import():
    d = request.get_json(silent=True) or {}
    st = load_settings()
    lst = st.get("ytchannels") or []
    have = {x.get("cid") for x in lst}
    added = 0
    for c in d.get("channels") or []:
        cid = str(c.get("id", ""))
        if not re.fullmatch(r"UC[\w-]{22}", cid) or cid in have or len(lst) >= 400:
            continue
        lst.append({"name": str(c.get("title") or cid)[:100], "url": f"https://www.youtube.com/channel/{cid}", "cid": cid,
                    "avatar": "", "seen": [], "init": True})
        have.add(cid)
        added += 1
    st["ytchannels"] = lst
    later = st.get("ytlater") or []
    ids = {x["id"] for x in later}
    nv = 0
    for vid in (d.get("videos") or [])[:2000]:
        vid = str(vid)
        if re.fullmatch(r"[\w-]{11}", vid) and vid not in ids and len(later) < 1000:
            later.append({"id": vid, "title": "", "channel": "", "duration": 0, "avatar": "", "at": time.time() - len(later)})
            ids.add(vid)
            nv += 1
    st["ytlater"] = later
    save_settings(st)
    _ytfeed["at"] = 0.0
    _ytch["at"] = 0.0
    if nv and not _yt_fill_busy["on"]:
        _yt_fill_busy["on"] = True
        threading.Thread(target=_yt_fill_titles, daemon=True).start()
    return jsonify(ok=True, channels=added, videos=nv)


@app.get("/api/ytw/<vid>/info")
def api_ytw_info(vid):
    if not re.fullmatch(r"[\w-]{6,20}", vid):
        abort(404)
    with _ytw_locks.setdefault(vid, threading.Lock()):       # předběžné načtení a otevření videa se nespouští dvakrát
        d = _ytw.get(vid)
        if not d or time.time() - d["at"] > 3 * 3600:
            try:
                d = _ytw[vid] = _ytw_extract(_ytw_alias.get(vid) or f"https://www.youtube.com/watch?v={vid}", vid if vid in _ytw_alias else None)
            except Exception as e:  # noqa: BLE001
                return jsonify(error=f"Video se nepodařilo načíst: {str(e)[:160]}"), 502
            _ytw_prune()
    qs = [{"q": k, "proto": d["formats"][k]["proto"], "dual": "aurl" in d["formats"][k], "fps": d["formats"][k].get("fps", 0), "codec": d["formats"][k].get("codec", ""), "vc": d["formats"][k].get("vc", ""), "ext": d["formats"][k].get("ext", "mp4"), "w": d["formats"][k].get("w", 0), "tbr": d["formats"][k].get("tbr", 0)} for k in sorted(d["formats"], key=lambda k: -d["formats"][k]["h"])]
    return jsonify(id=vid, title=d["title"], channel=d["channel"], duration=d["duration"], live=d["live"], qualities=qs,
                   url=d.get("src") or f"https://www.youtube.com/watch?v={vid}")


_ytdur = {}
_ytdur_busy = set()
try:
    _ytdur.update(json.loads((DATA / "ytdur.json").read_text(encoding="utf-8")))
except (OSError, ValueError):
    pass


def _ytdur_fetch(vid):
    """Délka videa z jeho stránky (lehký požadavek); výsledek se ukládá."""
    try:
        d = _ytw.get(vid)
        if d and d.get("duration"):
            _ytdur[vid] = int(d["duration"])
            return
        req = urllib.request.Request(f"https://www.youtube.com/watch?v={vid}", headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US,en;q=0.9", "Cookie": "CONSENT=YES+1; SOCS=CAI"})
        with urllib.request.urlopen(req, timeout=8) as r:
            html = r.read(1_500_000).decode("utf-8", "ignore")
        m = re.search(r'"lengthSeconds":\s*"(\d+)"', html)
        if m and int(m.group(1)) > 0:
            _ytdur[vid] = int(m.group(1))
    except Exception:  # noqa: BLE001
        pass
    finally:
        _ytdur_busy.discard(vid)


def _ytdur_run(ids):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(_ytdur_fetch, ids))
    try:
        (DATA / "ytdur.json").write_text(json.dumps(dict(list(_ytdur.items())[-3000:])), encoding="utf-8")
    except OSError:
        pass


@app.get("/api/ytw/dur")
def api_ytw_dur():
    """Délky videí z paměti; chybějící se doplní na pozadí a klient se zeptá znovu."""
    ids = [i for i in (request.args.get("ids") or "").split(",") if re.fullmatch(r"[\w-]{11}", i)][:60]
    miss = [i for i in ids if i not in _ytdur and i not in _ytdur_busy]
    _ytdur_busy.update(miss)
    if miss:
        threading.Thread(target=_ytdur_run, args=(miss,), daemon=True).start()
    return jsonify(dur={i: _ytdur[i] for i in ids if i in _ytdur}, pending=any(i not in _ytdur for i in ids))


@app.get("/api/ytw/<vid>/sb")
def api_ytw_sb(vid):
    """Údaje k náhledům na časové ose (sady snímků po mřížce)."""
    d = _ytw.get(vid)
    if not d or d.get("live"):
        return jsonify(sb=None)
    with _ytw_locks.setdefault(vid, threading.Lock()):
        if not d.get("sb") and not d.get("sbtry"):
            d["sbtry"] = True
            try:       # rychlý klient náhledy nevrací: jednou je dohledáme běžnou cestou
                d["sb"] = _ytw_extract_do(d.get("src") or f"https://www.youtube.com/watch?v={vid}", vid, {"skip": ["translated_subs"]}).get("sb")
            except Exception:  # noqa: BLE001
                pass
    sb = d.get("sb")
    if not sb:
        return jsonify(sb=None)
    return jsonify(sb={k: sb[k] for k in ("w", "h", "rows", "cols", "per")} | {"n": len(sb["frags"])})


@app.get("/api/ytw/<vid>/sb/<int:n>")
def api_ytw_sb_img(vid, n):
    d = _ytw.get(vid)
    sb = d and d.get("sb")
    if not sb or n < 0 or n >= len(sb["frags"]):
        abort(404)
    u = sb["frags"][n]
    if not re.match(r"https://[\w.-]+\.(ytimg\.com|googlevideo\.com|youtube\.com)/", u):
        abort(404)
    try:
        with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"}), timeout=10) as r:
            data = r.read()
    except Exception:  # noqa: BLE001
        abort(502)
    resp = app.response_class(data, mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "max-age=3600"
    return resp


def _ytw_prune():
    """Přehrávač si pamatuje jen posledních pár videí (odkazy stejně za hodinu expirují)."""
    if len(_ytw) > 80:
        for k in sorted(_ytw, key=lambda k: _ytw[k].get("at", 0))[: len(_ytw) - 40]:
            _ytw.pop(k, None)
            _ytw_locks.pop(k, None)


def _ytw_get(vid, fid):
    d = _ytw.get(vid)
    if not d or fid not in d["formats"]:
        abort(404)
    return d, d["formats"][fid]


def _ytw_open(url, headers, rng=None):
    h = dict(headers)
    if rng:
        h["Range"] = rng
    return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=20)


@app.get("/api/ytw/<vid>/<fid>/s")
@app.get("/api/ytw/<vid>/<fid>/a")
def api_ytw_stream(vid, fid):
    d, f = _ytw_get(vid, fid)
    if request.path.endswith("/a"):
        if "aurl" not in f:
            abort(404)
        f = {"url": f["aurl"], "headers": f["aheaders"], "proto": "http"}
    if f["proto"] == "hls":
        try:
            with _ytw_open(f["url"], f["headers"]) as r:
                text = r.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            abort(502)
        d["allowed"].add(f["url"])
        return app.response_class(_ytw_rewrite(text, f["url"], vid, fid, d["allowed"]), mimetype="application/vnd.apple.mpegurl")
    # YouTube zpomaluje dlouhá stahování jedním dechem, proto se čte po kouskách (jako to dělá yt-dlp)
    CH = 8 * 1024 * 1024
    m = re.match(r"bytes=(\d*)-(\d*)", request.headers.get("Range") or "")
    start = int(m.group(1)) if m and m.group(1) else 0
    end_req = int(m.group(2)) if m and m.group(2) else None
    try:
        r = _ytw_open(f["url"], f["headers"], f"bytes={start}-{start + CH - 1 if end_req is None else min(end_req, start + CH - 1)}")
    except urllib.error.HTTPError as e:
        abort(416 if e.code == 416 else 502)
    except Exception:  # noqa: BLE001
        abort(502)
    cr = re.match(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("Content-Range") or "")
    total = int(cr.group(3)) if cr else None
    if total is None:            # server nezná rozsahy: pošli, co je
        hdrs = {k: v for k, v in r.headers.items() if k.lower() in ("content-type", "content-length", "accept-ranges")}
        def gen0():
            try:
                while True:
                    chunk = r.read(1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                r.close()
        return app.response_class(gen0(), status=200, headers=hdrs)
    last = total - 1 if end_req is None else min(end_req, total - 1)
    hdrs = {"Content-Type": r.headers.get("Content-Type", "video/mp4"), "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{last}/{total}", "Content-Length": str(last - start + 1)}

    def gen():
        pos, cur = start, r
        try:
            while True:
                while True:
                    chunk = cur.read(1024 * 1024)
                    if not chunk:
                        break
                    pos += len(chunk)
                    yield chunk
                cur.close()
                if pos > last:
                    return
                try:
                    cur = _ytw_open(f["url"], f["headers"], f"bytes={pos}-{min(last, pos + CH - 1)}")
                except Exception:  # noqa: BLE001
                    return
        finally:
            try:
                cur.close()
            except Exception:  # noqa: BLE001
                pass
    if not m:
        hdrs.pop("Content-Range")
        return app.response_class(gen(), status=200, headers=hdrs)
    return app.response_class(gen(), status=206, headers=hdrs)


def _ytw_rewrite(text, base, vid, fid, allowed):
    import base64
    from urllib.parse import urljoin

    def wrap(u):
        full = urljoin(base, u)
        allowed.add(full)
        return f"/api/ytw/{vid}/{fid}/p?u=" + base64.urlsafe_b64encode(full.encode()).decode()

    out = []
    for line in text.splitlines():
        if not line.strip():
            out.append(line)
        elif line.startswith("#"):
            out.append(re.sub(r'URI="([^"]+)"', lambda m: f'URI="{wrap(m.group(1))}"', line))
        else:
            out.append(wrap(line.strip()))
    return "\n".join(out) + "\n"


@app.get("/api/ytw/<vid>/<fid>/p")
def api_ytw_part(vid, fid):
    import base64
    d, f = _ytw_get(vid, fid)
    try:
        url = base64.urlsafe_b64decode(request.args.get("u", "").encode()).decode()
    except Exception:  # noqa: BLE001
        abort(400)
    if url not in d["allowed"] or not url.startswith("http"):
        abort(403)
    try:
        with _ytw_open(url, f["headers"]) as r:
            body = r.read()
    except Exception:  # noqa: BLE001
        abort(502)
    if body[:7] == b"#EXTM3U":
        return app.response_class(_ytw_rewrite(body.decode("utf-8", "replace"), url, vid, fid, d["allowed"]), mimetype="application/vnd.apple.mpegurl")
    return app.response_class(body, mimetype="application/octet-stream")


# ----------------------------------------------------------------- vlastní přehrávač (Kick)
_play_cache = {}   # id úlohy -> {"url", "headers", "at", "allowed": set()}


def _play_source(jid):
    job = jobs.get(jid)
    if not job or job.get("kind") != "live":
        abort(404)
    c = _play_cache.get(jid)
    if not c or time.time() - c["at"] > 120:
        import live
        direct, headers = live._resolve(job["url"])
        if not direct:
            abort(404)
        c = {"url": direct, "headers": headers or {}, "at": time.time(), "allowed": (c or {}).get("allowed", set())}
        _play_cache[jid] = c
    return c


def _play_rewrite(text, base, jid, allowed):
    import base64
    from urllib.parse import urljoin

    def wrap(u):
        full = urljoin(base, u)
        allowed.add(full)
        return f"/api/play/{jid}/p?u=" + base64.urlsafe_b64encode(full.encode()).decode()

    out = []
    for line in text.splitlines():
        if not line.strip():
            out.append(line)
        elif line.startswith("#"):
            out.append(re.sub(r'URI="([^"]+)"', lambda m: f'URI="{wrap(m.group(1))}"', line))
        else:
            out.append(wrap(line.strip()))
    return "\n".join(out) + "\n"


def _play_fetch(jid, url):
    c = _play_source(jid)
    req = urllib.request.Request(url, headers=c["headers"])
    with urllib.request.urlopen(req, timeout=15) as r:
        body = r.read()
        ctype = r.headers.get("Content-Type", "application/octet-stream")
    if body[:7] == b"#EXTM3U":
        return _play_rewrite(body.decode("utf-8", "replace"), url, jid, c["allowed"]).encode(), "application/vnd.apple.mpegurl"
    return body, ctype


@app.get("/api/play/<jid>/master.m3u8")
def api_play_master(jid):
    c = _play_source(jid)
    c["allowed"].add(c["url"])
    try:
        body, ctype = _play_fetch(jid, c["url"])
    except Exception:  # noqa: BLE001
        abort(502)
    return app.response_class(body, mimetype=ctype)


@app.get("/api/play/<jid>/p")
def api_play_part(jid):
    import base64
    try:
        url = base64.urlsafe_b64decode(request.args.get("u", "").encode()).decode()
    except Exception:  # noqa: BLE001
        abort(400)
    c = _play_cache.get(jid)
    if not c or url not in c["allowed"] or not url.startswith("http"):
        abort(403)
    try:
        body, ctype = _play_fetch(jid, url)
    except Exception:  # noqa: BLE001
        abort(502)
    return app.response_class(body, mimetype=ctype)


def embed_url(url, vid=None):
    """Adresa vestavěného přehrávače (YouTube, Twitch, Kick) nebo None."""
    m = re.search(r"(?:youtu\.be/|[?&]v=|/live/|/embed/)([\w-]{11})", url)
    if m or ("youtube.com" in url and vid):
        return f"https://www.youtube.com/embed/{m.group(1) if m else vid}?autoplay=1&mute=1&enablejsapi=1"
    m = re.match(r"https?://(?:[\w-]+\.)?twitch\.tv/([\w]+)/?(?:$|\?)", url)
    if m and m.group(1).lower() not in ("videos", "directory"):
        return f"https://player.twitch.tv/?channel={m.group(1)}&parent=127.0.0.1&parent=localhost&muted=true&autoplay=true"
    m = re.match(r"https?://(?:www\.)?kick\.com/([\w-]+)/?(?:$|\?)", url)
    if m:
        return f"https://player.kick.com/{m.group(1)}?autoplay=true&muted=true"
    return None


def start_live(url, layout=None, manual=False, record=True):
    """Spustí nahrávání živého streamu. Automaticky: hotové části se samy zpracují. Ručně: stream se jen nahrává a klipy se zadávají časem."""
    import live
    info = live.probe(url)
    sess = uuid.uuid4().hex[:6]
    job = add_job(url, title=f"Živě: {info['title']}", source="živě", start=False, kind="live", layout=layout)
    job.update(status="running" if record else "watching", stage="Připojuji se ke streamu" if record else "Jen sledování, nic se nenahrává", pct=0, parts=0, marks=[], ranges=[], marks_only=False, t0=None,
               manual=manual, pieces=[], pending=[], finished=False, embed=embed_url(url, info.get("id")),
               clock0=(info.get("start_ts") if isinstance(info.get("start_ts"), (int, float)) and 0 < time.time() - info["start_ts"] < 86400 * 2 else None))
    job["clock_mode"] = "auto" if job["clock0"] else "recording"
    live_dir = DATA / "live"

    def on_part(path, idx, started):
        now = time.time()
        try:
            Path(str(path) + ".json").write_text(json.dumps({"title": info["title"], "url": url, "started": started, "ended": now, "part": idx},
                                                            ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        if job["manual"]:                # ruční režim: část se jen uschová, klipy vznikají podle zadaných časů
            job["pieces"].append({"path": str(path), "start": started, "end": now})
            job["parts"] = idx
            threading.Thread(target=dispatch_manual, args=(job, info["title"], sess), daemon=True).start()
            return
        offsets = [round(m - started, 1) for m in job["marks"] if started - 2 <= m <= now + 2]
        ranges = []
        for ws, we in job["ranges"]:
            lo, hi = max(ws, started), min(we, now)
            if hi - lo >= 3:
                ranges.append([round(lo - started, 1), round(hi - started, 1)])
        if job.get("marks_only") and not offsets and not ranges:
            Path(path).unlink(missing_ok=True)        # v této části nic neoznačeno, nezpracovává se
            job["log"].append(f"Část {idx}: bez značek, přeskočeno.")
            return
        add_job(str(path), title=f"{info['title']} (část {idx})", source="živě", live=True,
                local_id=f"live-{sess}-{idx:03d}", stream_url=url, layout=job.get("layout"), marks=offsets, ranges=ranges,
                marks_only=bool(job.get("marks_only")), keep_recording=True)
        job["parts"] = idx
        job["log"].append(f"Část {idx} nahrána, zpracovává se.")

    def run():
        chunk_s = 300 if job["manual"] else max(5, min(120, int(load_settings().get("live_chunk_min") or 30))) * 60
        try:
            live.record(url, live_dir, sess, chunk_s, on_part, lambda: bool(job.get("cancel")),
                        lambda t, p=None: (job.update(t0=job["t0"] or time.time()) if t.startswith("Nahrávám") else None,
                                           job.update(stage=t, **({'pct': p} if p is not None else {}))), log=lambda m: (job["log"].append(str(m)), job["log"].__delitem__(slice(None, -200))))
            job["finished"] = True
            if job["manual"]:
                dispatch_manual(job, info["title"], sess)
            job.update(status="done", pct=100,
                       stage=(f"Stream skončil, nahráno částí: {len(job['pieces'])}. Klipy jde dál zadávat časem od–do." if job["manual"]
                              else f"Stream skončil, nahráno částí: {job.get('parts', 0)}"))
        except Exception as e:  # noqa: BLE001
            job.update(status="error", stage="Chyba", error=str(e)[:400] or type(e).__name__)
        job["cancel"] = False

    def begin():
        threading.Thread(target=run, daemon=True).start()

    if record:
        begin()
    else:
        job["_begin"] = begin        # nahrávání se spustí později tlačítkem
    return job


@app.post("/api/jobs")
def api_add_job():
    body = request.json or {}
    url = body.get("url", "").strip()
    if not (YT_RE.match(url) or LIVE_RE.match(url)):
        return jsonify(error="Zadej platný odkaz na YouTube, Twitch nebo Kick."), 400
    layout = body.get("layout") if body.get("layout") in ("speaker", "split", "stream") else None
    section = None
    if body.get("from") or body.get("to"):
        a, b = parse_time(body.get("from")), parse_time(body.get("to"))
        if a is None or b is None or b - a < 3:
            return jsonify(error="Zadej čas od a do (třeba 1:23:10 a 1:24:05), úsek musí mít aspoň 3 sekundy."), 400
        if b - a > 900:
            return jsonify(error="Úsek může mít nejvýš 15 minut."), 400
        section = [a, b]
    if re.search(r"youtube\.com/(@|channel/|c/|user/)", url) and "watch?v=" not in url and "/live" not in url:
        return jsonify(error="Tohle je odkaz na kanál. Přidej ho v záložce Kanály."), 400
    vod = bool(LIVE_RE.match(url) and re.search(r"/videos?/|/clips?/", url))      # záznam streamu na Twitchi/Kicku
    if not vod and (LIVE_RE.match(url) or "/live" in url or "watch?v=" in url):
        import live
        pr = live.probe(url)
        if pr["live"] and section:
            return jsonify(error="Stream právě běží. Úsek zadej přímo u nahrávání v záložce Fronta."), 400
        if pr["live"]:
            mode = body.get("live_mode")
            return jsonify(_public_job(start_live(url, layout, manual=mode == "manual", record=mode != "watch")))
        vod = pr.get("was_live", False)         # YouTube: skončený stream
    if LIVE_RE.match(url) and not vod:
        return jsonify(error="Stream právě neběží. Zadej odkaz, až bude živě, nebo odkaz na záznam."), 400
    extra = {**({"layout": layout} if layout else {}), **({"stream": True} if vod else {}), **({"section": section} if section else {})}
    return jsonify(_public_job(add_job(url, **extra)))


@app.delete("/api/jobs/<jid>")
def api_delete_job(jid):
    job = jobs.get(jid)
    if not job:
        abort(404)
    if job["status"] == "running":
        return jsonify(error="Běžící úlohu nelze smazat."), 409
    if job["status"] in ("waiting", "error") and (job.get("info") or {}).get("path"):
        Path(job["info"]["path"]).unlink(missing_ok=True)  # stažené video zabírá hodně místa
    job["status"] = "cancelled"
    with jobs_lock:
        jobs.pop(jid, None)
        if jid in job_order:
            job_order.remove(jid)
        _persist_jobs()
    return jsonify(ok=True)


@app.post("/api/jobs/<jid>/retry")
def api_retry_job(jid):
    job = jobs.get(jid)
    if not job or job["status"] != "error":
        abort(404)
    job.update(status="queued", stage="Čeká ve frontě", pct=0, error=None, log=[])
    job_queue.put(jid)
    return jsonify(ok=True)


@app.get("/api/jobs/<jid>/prompts")
def api_job_prompts(jid):
    job = jobs.get(jid)
    if not job or not job.get("prompts"):
        abort(404)
    return jsonify(parts=job["prompts"])


@app.post("/api/jobs/<jid>/answers")
def api_job_answers(jid):
    job = jobs.get(jid)
    if not job or job["status"] != "waiting":
        abort(404)
    answers = (request.json or {}).get("answers") or []
    candidates, problems = [], []
    for i, text in enumerate(answers[: len(job["prompts"])]):
        if not str(text or "").strip():
            continue
        try:
            candidates += parse_answer(text)
        except ValueError as e:
            problems.append(f"Část {i + 1}: {e}")
    if problems:
        return jsonify(error=" ".join(problems)), 400
    if not candidates:
        return jsonify(error="Vložte alespoň jednu odpověď od Claude."), 400
    cfg = build_cfg()
    clips = finalize(candidates, load_transcript(cfg, job["info"]["id"]), cfg)
    if not clips:
        return jsonify(error=(
            f"Žádný z vybraných momentů nemá vhodnou délku ({cfg['min_clip_seconds']}–{cfg['max_clip_seconds']} s) "
            "nebo se navzájem překrývají. Požádejte Claude o jiný výběr se správnou délkou.")), 400
    with jobs_lock:
        job.update(phase="review", pending_clips=clips, status="waiting", pct=58, error=None,
                   stage="Čeká na vás: zkontrolujte vybrané klipy")
        _persist_jobs()
    return jsonify(ok=True, clips=len(clips))


@app.get("/api/jobs/<jid>/review")
def api_job_review(jid):
    job = jobs.get(jid)
    if not job or job.get("phase") != "review" or job["status"] != "waiting":
        abort(404)
    info = job.get("info") or {}
    return jsonify(clips=[{k: c.get(k) for k in ("title", "hook", "reason", "score", "start", "end")}
                          for c in job.get("pending_clips") or []],
                   has_video=bool(info.get("path")) and Path(info["path"]).exists())


@app.get("/api/jobs/<jid>/source")
def api_job_source(jid):
    job = jobs.get(jid)
    path = Path(((job or {}).get("info") or {}).get("path") or "")
    if not job or job.get("phase") != "review" or not path.is_file():
        abort(404)
    return send_file(path, conditional=True)


@app.post("/api/jobs/<jid>/render")
def api_job_render(jid):
    job = jobs.get(jid)
    if not job or job.get("phase") != "review" or job["status"] != "waiting":
        abort(404)
    base = job.get("pending_clips") or []
    duration = float((load_transcript(build_cfg(), job["info"]["id"]) or {}).get("duration") or 0)
    chosen = []
    for item in (request.json or {}).get("clips") or []:
        try:
            i = int(item["i"])
            if not item.get("keep", True):
                continue
            start, end = float(item["start"]), float(item["end"])
        except (KeyError, TypeError, ValueError):
            return jsonify(error="Neplatné hodnoty u klipu."), 400
        if not 0 <= i < len(base):
            continue
        if duration:
            end = min(end, duration)
        if start < 0 or end - start < 3:
            return jsonify(error=f"Klip {i + 1}: konec musí být aspoň 3 sekundy za začátkem."), 400
        if end - start > 180:
            return jsonify(error=f"Klip {i + 1} je delší než 3 minuty."), 400
        chosen.append({**base[i], "start": round(start, 2), "end": round(end, 2),
                       "title": str(item.get("title") or base[i]["title"]).strip()[:120] or base[i]["title"]})
    if not chosen:
        return jsonify(error="Ponechte aspoň jeden klip, nebo úlohu odeberte."), 400
    with jobs_lock:
        job.update(phase="render", pending_clips=chosen, status="queued", pct=60, error=None,
                   stage="Čeká ve frontě (vytváření klipů)")
        _persist_jobs()
    job_queue.put(jid)
    return jsonify(ok=True, clips=len(chosen))


@app.post("/api/channels")
def api_add_channel():
    data = request.json or {}
    url = data.get("url", "").strip()
    backfill = max(0, min(5, int(data.get("backfill", 0))))
    if not YT_RE.match(url):
        return jsonify(error="Zadej platný odkaz na kanál, např. https://www.youtube.com/@nazev."), 400
    try:
        videos = list_channel_videos(url, 5)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Kanál se nepodařilo načíst: {e}"[:300]), 400
    if not videos:
        return jsonify(error="V kanálu jsem nenašel žádná videa. Zkontroluj odkaz."), 400
    cfg = build_cfg()
    ch = {"url": url, "name": _channel_name(url), "enabled": True, "seen": [], "last_check": time.time(), "error": None}
    for i, v in enumerate(videos):  # videa jsou od nejnovějšího
        ch["seen"].append(v["id"])
        if i < backfill and _eligible(v, cfg):
            add_job(f"https://www.youtube.com/watch?v={v['id']}", v["title"], source=ch["name"])
    with channels_lock:
        chs = [c for c in load_channels() if c["url"] != url]
        chs.append(ch)
        save_channels(chs)
    return jsonify(ok=True)


@app.post("/api/channels/toggle")
def api_toggle_channel():
    url = (request.json or {}).get("url")
    with channels_lock:
        chs = load_channels()
        for c in chs:
            if c["url"] == url:
                c["enabled"] = not c.get("enabled", True)
        save_channels(chs)
    return jsonify(ok=True)


@app.post("/api/channels/delete")
def api_delete_channel():
    url = (request.json or {}).get("url")
    with channels_lock:
        save_channels([c for c in load_channels() if c["url"] != url])
    return jsonify(ok=True)


@app.post("/api/channels/check")
def api_check_channels():
    wake.set()
    return jsonify(ok=True)


@app.post("/api/settings")
def api_save_settings():
    data = request.json or {}
    s = load_settings()
    if "output_dir" in data:
        od = str(data["output_dir"] or "").strip().strip('"')
        if not od:
            s.pop("output_dir", None)
        else:
            p = Path(od).expanduser()
            try:
                if not p.is_absolute():
                    raise ValueError("Zadejte celou cestu ke složce, například D:\\Videa.")
                p.mkdir(parents=True, exist_ok=True)
                probe = p / ".zapis-test"
                probe.write_text("ok")
                probe.unlink()
            except Exception as e:  # noqa: BLE001
                return jsonify(error=f"Do této složky nejde zapisovat ({e})."), 400
            s["output_dir"] = str(p)
    if data.get("api_key"):
        s["api_key"] = data["api_key"].strip()
    if data.get("clear_api_key"):
        s.pop("api_key", None)
    if data.get("gemini_key"):
        s["gemini_key"] = str(data["gemini_key"]).strip()
    elif data.get("clear_gemini_key"):
        s.pop("gemini_key", None)
    if "layout_mode" in data and data["layout_mode"] not in ("auto", "split", "speaker", "stream"):
        return jsonify(error="Neznámé rozložení videa."), 400
    if "stream_cam_corner" in data and data["stream_cam_corner"] not in ("br", "bl", "tr", "tl"):
        return jsonify(error="Neznámá poloha kamery."), 400
    if "clip_style" in data and data["clip_style"] not in ("general", "stream"):
        return jsonify(error="Neznámý typ klipů."), 400
    if "selection_mode" in data and data["selection_mode"] not in ("manual", "api", "local", "gemini"):
        return jsonify(error="Neznámý způsob výběru momentů."), 400
    for k in STR_KEYS:
        if k in data:
            s[k] = str(data[k])
    for k in INT_KEYS:
        if k in data:
            try:
                s[k] = int(data[k])
            except (TypeError, ValueError):
                return jsonify(error=f"Hodnota {k} musí být číslo."), 400
    if "keep_source" in data:
        s["keep_source"] = bool(data["keep_source"])
    if "subtitles" in data:
        sub = s.setdefault("subtitles", {})
        d = data["subtitles"]
        if "highlight_color" in d:
            color = str(d["highlight_color"]).strip().lstrip("#")
            if not re.fullmatch(r"[0-9a-fA-F]{6}", color):
                return jsonify(error="Barva musí být ve tvaru 6 znaků, např. FFD400."), 400
            sub["highlight_color"] = color
        for k in ("size", "words_per_line"):
            if k in d:
                sub[k] = int(d[k])
        for bk in ("emphasis", "hook_overlay"):
            if bk in d:
                sub[bk] = bool(d[bk])
        if "uppercase" in d:
            sub["uppercase"] = bool(d["uppercase"])
        if "style" in d:
            if d["style"] not in ("karaoke", "box", "plain", "word", "soft", "pill", "neon", "bold", "retro", "underline", "outline"):
                return jsonify(error="Neznámý styl titulků."), 400
            sub["style"] = d["style"]
    save_settings(s)
    build_cfg()
    return jsonify(ok=True, has_api_key=has_api_key())


@app.get("/api/outputs")
def api_outputs():
    out = Path(build_cfg()["output_dir"])
    items = []
    for meta in out.glob("*/clips.json"):
        try:
            d = json.loads(meta.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        d["mtime"] = meta.stat().st_mtime
        items.append(d)
    items.sort(key=lambda d: d["mtime"], reverse=True)
    return jsonify(items)


@app.get("/media/<vid>/<path:name>")
def media(vid, name):
    folder = Path(build_cfg()["output_dir"]).resolve() / vid
    return send_from_directory(folder, name, as_attachment=bool(request.args.get("dl")))


@app.delete("/api/outputs/<vid>")
def api_delete_output(vid):
    folder = (Path(build_cfg()["output_dir"]).resolve() / vid)
    if not re.fullmatch(r"[\w-]+", vid) or not folder.is_dir():
        abort(404)
    shutil.rmtree(folder)
    return jsonify(ok=True)


def _storage_busy():
    return any(j.get("status") in ("running", "queued") for j in jobs.values())


def _storage_paths():
    c = build_cfg()
    return DATA, c["output_dir"], c["work_dir"]


@app.get("/api/storage")
def api_storage():
    return jsonify(storage.overview(*_storage_paths()))


@app.post("/api/storage/delete")
def api_storage_delete():
    item = str((request.json or {}).get("id") or "")
    if item.split(":", 1)[0] in ("work", "live") and _storage_busy():
        return jsonify(error="Právě se zpracovává video. Počkejte, až úlohy doběhnou, nebo je ukončete."), 409
    try:
        freed = storage.delete(item, *_storage_paths())
    except KeyError as e:
        return jsonify(error=str(e.args[0])), 404
    except OSError as e:
        return jsonify(error=f"Smazání se nepovedlo: {e.strerror or e}"), 500
    return jsonify(ok=True, freed=freed)


@app.post("/api/storage/move")
def api_storage_move():
    body = request.get_json(silent=True) or {}
    item, dest = str(body.get("id") or ""), str(body.get("dest") or "").strip()
    if not dest:
        return jsonify(error="Vyberte cílovou složku."), 400
    if item.split(":", 1)[0] == "live" and _storage_busy():
        return jsonify(error="Právě se zpracovává video. Počkejte, až úlohy doběhnou."), 409
    try:
        target = storage.move(item, dest, *_storage_paths())
    except KeyError as e:
        return jsonify(error=str(e.args[0])), 404
    except (ValueError, OSError, shutil.Error) as e:
        return jsonify(error=str(e) if isinstance(e, ValueError) else f"Přesun se nepovedl: {getattr(e, 'strerror', None) or e}"), 400
    return jsonify(ok=True, path=target)


@app.post("/api/open-folder")
def api_open_folder():
    folder = Path(build_cfg()["output_dir"]).resolve()
    folder.mkdir(exist_ok=True)
    system = platform.system()
    try:
        if system == "Windows":
            os.startfile(folder)  # noqa: S606
        elif system == "Darwin":
            subprocess.Popen(["open", str(folder)])
        else:
            subprocess.Popen(["xdg-open", str(folder)])
    except OSError:
        return jsonify(error="Složku se nepodařilo otevřít.", path=str(folder)), 500
    return jsonify(ok=True, path=str(folder))


# ----------------------------------------------------------------- YouTube

yt_state = {}     # jednorázový kód proti podvrženému přihlášení
yt_uploads = {}   # "vid/soubor" -> {"status", "pct", "url", "error"}


def _yt_redirect():
    return f"http://127.0.0.1:{request.host.rsplit(':', 1)[-1]}/api/yt/callback"


@app.post("/api/yt/client")
def api_yt_client():
    import youtube
    try:
        cid, sec = youtube.parse_client(str((request.get_json(silent=True) or {}).get("json", "")))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    s = load_settings()
    s["yt_client"] = [cid, sec]
    s.pop("yt_token", None)
    save_settings(s)
    return jsonify(ok=True)


@app.post("/api/yt/connect")
def api_yt_connect():
    import youtube
    s = load_settings()
    if not s.get("yt_client"):
        return jsonify(error="Nejdřív vložte soubor z Google Cloud."), 400
    yt_state["value"] = uuid.uuid4().hex
    return jsonify(url=youtube.auth_url(s["yt_client"][0], _yt_redirect(), yt_state["value"]))


@app.get("/api/yt/callback")
def api_yt_callback():
    import youtube
    s = load_settings()
    code = request.args.get("code")
    if not code or not s.get("yt_client") or not yt_state.get("value") or request.args.get("state") != yt_state.pop("value", None):
        return "Přihlášení se nepovedlo nebo bylo zrušeno. Zavřete tuto kartu a zkuste to v aplikaci znovu.", 400
    try:
        s["yt_token"] = youtube.exchange_code(s["yt_client"], code, _yt_redirect())
    except Exception as e:  # noqa: BLE001
        return f"Přihlášení se nepovedlo: {e}", 400
    save_settings(s)
    return ("<meta charset=utf-8><body style='font:18px system-ui;padding:40px'>"
            "Hotovo, YouTube je propojený. Tuto kartu můžete zavřít a vrátit se do aplikace.</body>")


@app.post("/api/yt/disconnect")
def api_yt_disconnect():
    s = load_settings()
    s.pop("yt_token", None)
    s.pop("yt_client", None)
    save_settings(s)
    return jsonify(ok=True)


@app.post("/api/yt/upload")
def api_yt_upload():
    import youtube
    data = request.get_json(silent=True) or {}
    vid, fname = str(data.get("vid", "")), str(data.get("file", ""))
    privacy = data.get("privacy") if data.get("privacy") in ("private", "unlisted", "public") else "private"
    publish_at = None
    if data.get("publish_at"):
        try:
            dt = datetime.datetime.fromisoformat(str(data["publish_at"]).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            return jsonify(error="Neplatné datum zveřejnění."), 400
        if dt <= datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=5):
            return jsonify(error="Čas zveřejnění musí být aspoň 5 minut v budoucnu."), 400
        publish_at = dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    s = load_settings()
    if not s.get("yt_token"):
        return jsonify(error="YouTube není propojený. Propojte ho v Nastavení."), 400
    folder = Path(build_cfg()["output_dir"]).resolve() / vid
    path = (folder / fname).resolve()
    if not re.fullmatch(r"[\w-]+", vid) or folder not in path.parents or not path.is_file():
        abort(404)
    meta = json.loads((folder / "clips.json").read_text(encoding="utf-8"))
    clip = next((c for c in meta.get("clips", []) if fname in (c.get("file"), c.get("file_cap"))), {})
    title = (clip.get("title") or fname).strip()
    if "#shorts" not in title.lower():
        title = title[:90].rstrip() + " #shorts"
    desc = "\n".join(x for x in (clip.get("hook"), f"Zdroj: {clip['source_link']}" if clip.get("source_link") else "", "#shorts") if x)
    key = f"{vid}/{fname}"
    if yt_uploads.get(key, {}).get("status") == "running":
        return jsonify(ok=True)
    yt_uploads[key] = {"status": "running", "pct": 0}

    def run():
        try:
            url = youtube.upload(path, title, desc, privacy, s["yt_client"], s["yt_token"], tags=["shorts"], publish_at=publish_at,
                                 on_progress=lambda f: yt_uploads[key].update(pct=int(f * 100)))
            yt_uploads[key] = {"status": "done", "pct": 100, "url": url, "privacy": privacy, "publish_at": publish_at}
        except Exception as e:  # noqa: BLE001
            yt_uploads[key] = {"status": "error", "error": str(e)[:300]}

    threading.Thread(target=run, daemon=True).start()
    return jsonify(ok=True)


def topic_key(title):
    """„Barvy 2 (EN) #shorts“ -> „barvy“: videa na stejné téma se poznají podle názvu bez čísla."""
    t = re.sub(r"#\w+|\(EN\)", "", str(title), flags=re.I)
    t = re.sub(r"[\s\-–:#.]*\d+\s*$", "", t.strip())
    return re.sub(r"\s+", " ", t).strip().lower()


def spread_topics(jobs, last_topic=None):
    """Přeskládá klipy tak, aby dva se stejným tématem nešly hned po sobě (kde to jde)."""
    groups = {}
    for j in jobs:
        groups.setdefault(j[4], []).append(j)
    out, prev = [], last_topic
    while any(groups.values()):
        cands = [k for k, v in groups.items() if v and k != prev] or [k for k, v in groups.items() if v]
        k = max(cands, key=lambda c: len(groups[c]))      # nejdřív z největší skupiny, ať se rozloží rovnoměrně
        out.append(groups[k].pop(0))
        prev = k
    return out


def next_slot(after):
    """Nejbližší termín po `after`: všední dny 14:00, víkendy 11:00 (místní čas), jeden za den."""
    day = after.astimezone().date()
    for _ in range(400):
        hour = 14 if day.weekday() < 5 else 11
        cand = datetime.datetime.combine(day, datetime.time(hour, 0)).astimezone()
        if cand > after:
            return cand
        day += datetime.timedelta(days=1)


@app.post("/api/yt/bulk")
def api_yt_bulk():
    """Hromadně nahraje klipy; každý naplánuje na další volný den (všední 14:00, víkend 11:00)."""
    import youtube
    data = request.get_json(silent=True) or {}
    items = [(str(i.get("vid", "")), str(i.get("file", ""))) for i in data.get("items", []) if isinstance(i, dict)]
    s = load_settings()
    if not s.get("yt_token"):
        return jsonify(error="YouTube není propojený. Propojte ho v Nastavení."), 400
    root = Path(build_cfg()["output_dir"]).resolve()
    jobs = []
    for vid, fname in items:
        folder = root / vid
        path = (folder / fname).resolve()
        if not re.fullmatch(r"[\w-]+", vid) or folder not in path.parents or not path.is_file():
            continue
        key = f"{vid}/{fname}"
        if yt_uploads.get(key, {}).get("status") in ("running", "queued", "done"):
            continue
        meta = json.loads((folder / "clips.json").read_text(encoding="utf-8"))
        clip = next((c for c in meta.get("clips", []) if fname in (c.get("file"), c.get("file_cap"))), {})
        if clip.get("lang") == "en" or str(clip.get("title", "")).rstrip().endswith("(EN)"):
            continue          # anglické verze se jen stahují, nahráváš je ručně
        title = (clip.get("title") or fname).strip()
        if "#shorts" not in title.lower():
            title = title[:90].rstrip() + " #shorts"
        desc = "\n".join(x for x in (clip.get("hook"), f"Zdroj: {clip['source_link']}" if clip.get("source_link") else "", "#shorts") if x)
        jobs.append((key, path, title, desc, topic_key(clip.get("title") or fname)))
        yt_uploads[key] = {"status": "queued", "pct": 0}
    if not jobs:
        return jsonify(error="Není co nahrát (klipy už jsou nahrané nebo ve frontě)."), 400
    jobs = spread_topics(jobs, s.get("yt_last_topic"))
    now = datetime.datetime.now().astimezone()
    last = s.get("yt_last_slot")
    after = now + datetime.timedelta(minutes=10)
    if last:
        try:
            after = max(after, datetime.datetime.fromisoformat(last))
        except ValueError:
            pass
    slots = []
    for _ in jobs:
        after = next_slot(after)
        slots.append(after)

    def run():
        for (key, path, title, desc, topic), slot in zip(jobs, slots):
            if slot <= datetime.datetime.now().astimezone() + datetime.timedelta(minutes=5):
                slot = next_slot(datetime.datetime.now().astimezone() + datetime.timedelta(minutes=10))
            pub = slot.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            yt_uploads[key] = {"status": "running", "pct": 0}
            try:
                url = youtube.upload(path, title, desc, "private", s["yt_client"], s["yt_token"], tags=["shorts"], publish_at=pub,
                                     on_progress=lambda f, k=key: yt_uploads[k].update(pct=int(f * 100)))
                yt_uploads[key] = {"status": "done", "pct": 100, "url": url, "privacy": "private", "publish_at": pub,
                                   "when": slot.strftime("%d.%m. %H:%M")}
                st = load_settings()
                st["yt_last_slot"] = slot.isoformat()
                st["yt_last_topic"] = topic
                save_settings(st)
            except Exception as e:  # noqa: BLE001
                yt_uploads[key] = {"status": "error", "error": str(e)[:300]}

    threading.Thread(target=run, daemon=True).start()
    return jsonify(ok=True, count=len(jobs), first=slots[0].strftime("%d.%m. %H:%M"), last=slots[-1].strftime("%d.%m. %H:%M"))


@app.get("/api/yt/uploads")
def api_yt_uploads():
    return jsonify(yt_uploads)


@app.get("/api/ping")
def api_ping():
    return jsonify(app=APP_ID)


@app.post("/api/pick-folder")
def api_pick_folder():
    """Otevře okno pro výběr složky (jen v okně aplikace)."""
    try:
        import webview
        if not webview.windows:
            raise RuntimeError("okno není k dispozici")
        kind = getattr(getattr(webview, "FileDialog", None), "FOLDER", None) or webview.FOLDER_DIALOG
        res = webview.windows[0].create_file_dialog(kind)
    except Exception:  # noqa: BLE001
        return jsonify(error="Výběr složky funguje jen v okně aplikace. Cestu můžete napsat do pole."), 400
    return jsonify(path=(res[0] if res else None))


_fs = {"on": False}


@app.post("/api/fullscreen")
def api_fullscreen():
    """Přepne okno aplikace na celou obrazovku a zpět (v prohlížeči to udělá stránka sama)."""
    want = (request.get_json(silent=True) or {}).get("on")
    try:
        import webview
        if not webview.windows:
            raise RuntimeError("okno není k dispozici")
        if want is None or bool(want) != _fs["on"]:
            webview.windows[0].toggle_fullscreen()
            _fs["on"] = not _fs["on"]
    except Exception:  # noqa: BLE001
        return jsonify(error="no-window"), 400
    return jsonify(on=_fs["on"])


@app.post("/api/open-url")
def api_open_url():
    """Otevře odkaz v běžném prohlížeči (okno aplikace odkazy samo neotevírá)."""
    url = str((request.json or {}).get("url") or "")
    if not re.match(r"https?://", url):
        return jsonify(error="Neplatný odkaz."), 400
    webbrowser.open(url)
    return jsonify(ok=True)


@app.post("/api/quit")
def api_quit():
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return jsonify(ok=True)


# ----------------------------------------------------------------- start

def _is_our_app(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1.5) as r:
            return json.loads(r.read().decode("utf-8")).get("app") == APP_ID
    except Exception:  # noqa: BLE001
        return False


def _port_free(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def run_native_window(url, port):
    """Spustí server na pozadí a ukáže aplikaci ve vlastním okně. Vrátí "closed" po zavření okna,
    "fallback" když okno nejde otevřít (server pak běží dál pro prohlížeč) a None, když chybí knihovna."""
    try:
        import webview
    except Exception:  # noqa: BLE001
        return None
    threading.Thread(target=lambda: app.run(host="127.0.0.1", port=port, threaded=True, use_reloader=False),
                     daemon=True).start()
    for _ in range(60):                                   # počkat, až server odpoví
        if _is_our_app(port):
            break
        time.sleep(0.25)
    try:
        try:
            webview.settings["ALLOW_DOWNLOADS"] = True    # stahování hlášení chyby a podobně
        except Exception:  # noqa: BLE001
            pass
        if sys.platform == "win32":      # hardwarové dekódování a vykreslování videa v okně aplikace
            os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
                                  "--ignore-gpu-blocklist --enable-gpu-rasterization --enable-zero-copy")
        webview.create_window("Podcast Clipper", url, width=1360, height=900, min_size=(1000, 680))
        webview.start()
        return "closed"
    except Exception as e:  # noqa: BLE001
        print(f"Okno aplikace se nepodařilo otevřít ({type(e).__name__}: {e}), použiji prohlížeč.")
        return "fallback"


def selftest():
    """Ověří, že je v sestavené aplikaci všechno potřebné. Výsledek jde do selftest.log."""
    import tempfile

    lines, failed = [], []

    def check(name, fn, required=True):
        try:
            lines.append(f"OK    {name}: {fn()}")
        except Exception as e:  # noqa: BLE001
            lines.append(f"{'CHYBA' if required else 'VAROVÁNÍ'} {name}: {type(e).__name__}: {e}")
            if required:
                failed.append(name)

    def t_ffmpeg():
        from platform_utils import ffmpeg_path, hidden_subprocess_kwargs
        out = subprocess.run([ffmpeg_path(), "-hide_banner", "-encoders"], capture_output=True, text=True,
                             **hidden_subprocess_kwargs()).stdout
        assert "libx264" in out and " aac " in out, "ffmpeg nemá libx264 nebo aac"
        return ffmpeg_path()

    def t_deno():
        found = shutil.which("deno")
        assert found, "deno nenalezen (stahování z YouTube může být omezené)"
        return found

    def t_font():
        from PIL import ImageFont
        import renderer
        ImageFont.truetype(str(renderer.FONT_PATH), 40)
        return str(renderer.FONT_PATH)

    def t_cv2():
        import cv2
        c = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        assert not c.empty(), "detektor tváří se nenačetl"
        return cv2.__version__

    def t_ytdlp():
        import yt_dlp
        import yt_dlp_ejs  # řešení výzev YouTube; bez něj stahování nefunguje
        return f"{yt_dlp.version.__version__}, ejs {getattr(yt_dlp_ejs, '__version__', 'ok')}"

    def t_whisper():
        import faster_whisper
        assets = Path(faster_whisper.__file__).parent / "assets"
        onnx = list(assets.glob("*.onnx"))
        assert onnx, f"chybí VAD model v {assets}"
        import ctranslate2
        return f"ctranslate2 {ctranslate2.__version__}, VAD {onnx[0].name}"

    def t_audio():
        from faster_whisper.audio import decode_audio
        from platform_utils import ffmpeg_path, hidden_subprocess_kwargs
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "a.wav"
            subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            "sine=frequency=300:duration=2", str(wav)], check=True, **hidden_subprocess_kwargs())
            audio = decode_audio(str(wav))
            assert len(audio) > 16000, "dekódování zvuku vrátilo málo dat"
            return f"{len(audio)} vzorků"

    def t_onnx():
        import faster_whisper
        import onnxruntime
        onnx = next((Path(faster_whisper.__file__).parent / "assets").glob("*.onnx"))
        onnxruntime.InferenceSession(str(onnx), providers=["CPUExecutionProvider"])
        return f"onnxruntime {onnxruntime.__version__}"

    def t_transcribe():
        from faster_whisper import WhisperModel
        from platform_utils import ffmpeg_path, hidden_subprocess_kwargs
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "a.wav"
            subprocess.run([ffmpeg_path(), "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            "sine=frequency=300:duration=3", str(wav)], check=True, **hidden_subprocess_kwargs())
            model = WhisperModel("tiny", device="cpu", compute_type="int8")
            segs, info = model.transcribe(str(wav), language="cs", word_timestamps=True, vad_filter=True)
            return f"model tiny funguje, segmentů: {len(list(segs))}"

    def t_manual():
        import selector
        segs = [{"start": i * 5.0, "end": i * 5.0 + 4.5, "text": f"věta {i}",
                 "words": [{"w": f"slovo{i}x{k}" + ("." if k == 7 else ""), "start": i * 5.0 + k * 0.55, "end": i * 5.0 + k * 0.55 + 0.5}
                           for k in range(8)]} for i in range(200)]
        tr = {"segments": segs, "duration": 1000.0}
        cfg = build_cfg()
        parts = selector.build_prompts(tr, cfg)
        assert parts and "PŘEPIS" in parts[0]["prompt"], "pokyny pro chat se nevytvořily"
        ans = '```json\n{"clips":[{"start":100,"end":150,"title":"T","hook":"h","score":80,"reason":"r"}]}\n```'
        clips = selector.finalize(selector.parse_answer(ans), tr, cfg)
        assert len(clips) == 1, "ruční výběr nevrátil klip"
        return f"{len(parts)} část, {len(clips)} klip"

    def t_storage():
        with tempfile.TemporaryDirectory() as tmp:
            out, work = Path(tmp) / "k", Path(tmp) / "w"
            (out / "v1").mkdir(parents=True)
            (out / "v1" / "a.mp4").write_bytes(b"x" * 1000)
            work.mkdir()
            o = storage.overview(tmp, out, work)
            assert o["groups"][0]["items"][0]["bytes"] == 1000, "Úložiště špatně počítá velikost"
            dest = Path(tmp) / "d"
            storage.move("clips:v1", dest, tmp, out, work)
            assert (dest / "v1" / "a.mp4").exists(), "přesun složky selhal"
            return "přehled i přesun fungují"

    def t_window():
        import webview
        return f"pywebview {getattr(webview, '__version__', 'ok')} (okno potřebuje Microsoft Edge WebView2, ve Windows 10 a 11 bývá)"

    def t_model_choice():
        import transcriber
        m, est = transcriber.choose_model({"whisper_model": "auto", "work_dir": str(DATA / "work"), "max_transcribe_minutes": 45}, 3600)
        assert m in transcriber.AUTO_ORDER, "automatický výběr modelu selhal"
        return f"1 h záznam: model {m}, odhad {est:.0f} min, vláken {transcriber._threads()}"

    def t_anthropic():
        import anthropic
        import selector  # noqa: F401
        return anthropic.__version__

    def t_ui():
        assert (UI_DIR / "index.html").exists()
        return str(UI_DIR)

    def t_render():
        import renderer
        from platform_utils import ffmpeg_path, hidden_subprocess_kwargs
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            subprocess.run(
                [ffmpeg_path(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
                 "-f", "lavfi", "-i", "sine=frequency=440", "-t", "3", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                 "-c:a", "aac", str(src)],
                check=True, **hidden_subprocess_kwargs())
            words = [{"w": w, "start": 0.3 + i * 0.4, "end": 0.6 + i * 0.4} for i, w in enumerate("Zkušební titulky děkuji".split())]
            out = Path(tmp) / "out.mp4"
            renderer.render_clip(src, {"start": 0.0, "end": 2.5}, words, build_cfg(), out)
            assert out.exists() and out.stat().st_size > 5000, "výstupní klip je prázdný"
            return f"{out.stat().st_size} B"

    check("ffmpeg", t_ffmpeg)
    check("deno", t_deno, required=FROZEN)  # v sestavené aplikaci musí být, ze zdrojů jen varování
    check("písmo titulků", t_font)
    check("OpenCV a detektor tváří", t_cv2, required=FROZEN)
    check("yt-dlp", t_ytdlp)
    check("faster-whisper", t_whisper)
    check("dekódování zvuku", t_audio)
    check("ONNX runtime (VAD)", t_onnx)
    check("zkušební přepis (model tiny)", t_transcribe, required=False)  # potřebuje internet
    check("ruční výběr momentů", t_manual)
    def t_gpu():
        import renderer
        return "h264_amf " + ("funguje" if renderer.gpu_encoder_ok() else "nedostupný (použije se CPU)")
    check("grafická karta (AMF)", t_gpu, required=False)
    check("okno aplikace (pywebview)", t_window, required=False)
    check("výběr modelu přepisu", t_model_choice)
    check("anthropic", t_anthropic)
    check("rozhraní", t_ui)
    check("úložiště", t_storage)
    check("zkušební render klipu", t_render)

    lines.append("VÝSLEDEK: " + ("SELHALO: " + ", ".join(failed) if failed else "vše v pořádku"))
    (DATA / "selftest.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 1 if failed else 0


def _warmup():
    """Na pozadí předem natáhne těžké moduly (yt-dlp, extraktor YouTube) a naváže spojení, aby první video nečekalo."""
    try:
        import yt_dlp
        from yt_dlp.extractor import youtube  # noqa: F401
        try:
            import yt_dlp_ejs  # noqa: F401
        except Exception:
            pass
        for h in ("www.youtube.com", "i.ytimg.com"):
            try:
                socket.getaddrinfo(h, 443)
            except Exception:
                pass
    except Exception:
        pass


def main():
    threading.Thread(target=_warmup, daemon=True).start()
    _clean_live_leftovers()
    multiprocessing.freeze_support()
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true", help="jen server, bez okna a bez prohlížeče")
    p.add_argument("--browser", action="store_true", help="místo okna aplikace otevřít prohlížeč")
    p.add_argument("--selftest", action="store_true", help="ověří sestavenou aplikaci a skončí")
    args = p.parse_args()

    try:        # záznam chyb se nesmí donekonečna zvětšovat: nad 5 MB se ponechá jen konec
        lg = DATA / "app.log"
        if lg.exists() and lg.stat().st_size > 5 * 1024 * 1024:
            lg.write_bytes(lg.read_bytes()[-1024 * 1024:])
    except OSError:
        pass
    redirect_output_when_windowed(DATA / "app.log")
    setup_environment()
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    if args.selftest:
        sys.exit(selftest())

    # Když už aplikace běží, jen otevřeme prohlížeč; jinak vezmeme první volný port.
    port = None
    for cand in range(args.port, args.port + 10):
        if _is_our_app(cand):
            if not args.no_browser:
                webbrowser.open(f"http://127.0.0.1:{cand}")
            print(f"Aplikace už běží na portu {cand}.")
            return
        if _port_free(cand):
            port = cand
            break
    if port is None:
        print("Nenašel jsem volný port.")
        sys.exit(1)

    (Path(tempfile.gettempdir()) / "PodcastClipper-Setup.exe").unlink(missing_ok=True)   # zbytek po aktualizaci
    _load_jobs()
    _clean_work()
    for jid in resume_ids:
        job_queue.put(jid)
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=watcher_loop, daemon=True).start()

    url = f"http://127.0.0.1:{port}"
    print(f"Podcast Clipper běží na {url}  (ukončení: tlačítko Ukončit v aplikaci nebo Ctrl+C)")
    if args.no_browser:
        app.run(host="127.0.0.1", port=port, threaded=True)
        return
    result = None if args.browser else run_native_window(url, port)
    if result == "closed":
        os._exit(0)                      # okno zavřeno: aplikace končí (rozdělané úlohy se po dalším spuštění obnoví)
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    if result == "fallback":             # server už běží na pozadí, jen čekáme
        while True:
            time.sleep(3600)
    app.run(host="127.0.0.1", port=port, threaded=True)


if __name__ == "__main__":
    main()
