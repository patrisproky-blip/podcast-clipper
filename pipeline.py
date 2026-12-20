"""Postup pro jedno video: příprava (stažení + přepis) -> výběr momentů -> vytvoření klipů."""
import json
import re
import unicodedata
from pathlib import Path

from downloader import download_video
from renderer import render_clip
from selector import select_moments
from transcriber import all_words, transcribe


def slugify(text, maxlen=50):
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:maxlen] or "klip"


def stream_name(title):
    """„Živě: Název (část 2)“ -> „Název“ (název streamu bez předpon a poznámek v závorce)."""
    t = re.sub(r"^\s*Živě:\s*", "", title or "")
    t = re.sub(r"\s*\([^()]*\)\s*$", "", t)
    return t.strip() or "stream"


def _prog(progress):
    def prog(pct, stage, **extra):
        if progress:
            progress(pct, stage, **extra)
    return prog


def transcript_path(cfg, vid):
    return Path(cfg["work_dir"]) / f"{vid}.transcript.json"


def load_transcript(cfg, vid):
    return json.loads(transcript_path(cfg, vid).read_text(encoding="utf-8"))


def prepare_video(url, cfg, log=print, progress=None):
    """Stáhne video a přepíše řeč. Vrátí (info, transcript)."""
    prog = _prog(progress)
    work = Path(cfg["work_dir"])
    log(f"Stahuji: {url}")
    prog(3, "Stahuji video")
    info = download_video(
        url, work, cfg["video_max_height"],
        on_progress=lambda f: prog(3 + int(12 * f), f"Stahuji video: {int(f * 100)} %"),
        section=cfg.get("download_section"),
    )
    if not info.get("id"):            # část živého streamu: lokální soubor
        info["title"] = cfg.get("local_title") or info["title"]
        info["id"] = "live-" + slugify(stream_name(info["title"]), 30) + "-" + slugify(Path(info["path"]).stem, 24)
    vid = info["id"]
    log(f"Staženo: {info['title']}")
    prog(15, "Přepisuji řeč (první spuštění stáhne model, může to chvíli trvat)", title=info["title"], vid=vid)

    log("Přepisuji řeč (první spuštění stáhne model Whisper)...")
    transcript = transcribe(
        info["path"], cfg, transcript_path(cfg, vid),
        progress=lambda f: prog(15 + int(40 * f), f"Přepisuji řeč: {int(f * 100)} %"),
        duration=info.get("duration"), log=log,
        on_stage=lambda t, f: prog(15 + int(5 * f), t),
    )
    if "loud" not in transcript:
        try:
            from audioenergy import loud_seconds, loudness_per_second
            prog(55, "Hledám hlasitá místa")
            transcript["loud"] = loud_seconds(loudness_per_second(info["path"]))
            transcript_path(cfg, vid).write_text(json.dumps(transcript, ensure_ascii=False), encoding="utf-8")
            log(f"Hlasitá místa: {len(transcript['loud'])} s")
        except Exception as e:  # noqa: BLE001
            transcript["loud"] = []
            log(f"Hlasitost zvuku se nepodařilo změřit ({type(e).__name__}), výběr poběží jen podle textu.")
    return info, transcript


def render_clips(info, transcript, clips, cfg, log=print, progress=None):
    """Z vybraných momentů vytvoří hotové klipy a zapíše clips.json."""
    prog = _prog(progress)
    vid = info["id"]
    if cfg.get("auto_stream_layout"):           # živý stream: sám najde kameru a podle toho zvolí rozložení
        try:
            from renderer import detect_stream_layout
            lay = detect_stream_layout(info["path"])
            keep_cam = cfg.get("layout_mode") == "stream"       # kamera dole jen když si to uživatel výslovně zvolil
            cfg = dict(cfg)
            if lay["corner"] == "speaker":
                cfg["layout_mode"] = "speaker"
            elif keep_cam and lay["corner"] != "none":
                cfg.update(layout_mode="stream", stream_cam_corner=lay["corner"], stream_cam_size=lay["size"])
            else:                                               # jeden záběr: jen hra, bez spodní kamery
                cfg.update(layout_mode="stream", stream_cam_corner="none")
            log(f"Rozložení streamu: {lay['corner']} ({lay['size']} %)")
        except Exception as e:  # noqa: BLE001
            log(f"Rozložení streamu se nepodařilo zjistit ({e}), použije se výchozí.")
            cfg = dict(cfg, layout_mode="stream")
    if not Path(info["path"]).exists():
        raise FileNotFoundError("Stažené video už neexistuje. Smažte tuto úlohu a zadejte video znovu.")

    out_dir = Path(cfg["output_dir"]) / f"{vid}"
    out_dir.mkdir(parents=True, exist_ok=True)
    words = all_words(transcript)

    import os
    import threading
    from concurrent.futures import ThreadPoolExecutor

    n = len(clips)
    cpus = os.cpu_count() or 4
    workers = max(1, min(n, 1 if cpus < 6 else 2 if cpus < 12 else 3))      # víc klipů najednou využije procesor lépe
    fracs, lock = [0.0] * n, threading.Lock()

    def report(i, f):
        with lock:
            fracs[i] = f
            done = sum(fracs)
            prog(65 + int(33 * done / n), f"Vytvářím klipy ({sum(1 for v in fracs if v >= 1)} z {n} hotovo): {int(100 * done / n)} %")

    import renderer as renderer_mod

    def work(item):
        i, clip = item
        name = (f"{slugify(stream_name(info['title']), 30)}_{i + 1:02d}_{slugify(clip['title'], 30)}.mp4"
                if vid.startswith("live-") else f"{i + 1:02d}_{slugify(clip['title'])}.mp4")
        log(f"Renderuji {i + 1}/{n}: {clip['title']} ({clip['start']:.0f}–{clip['end']:.0f} s)")
        layout = render_clip(info["path"], clip, words, cfg, out_dir / name, on_progress=lambda f: report(i, f))
        report(i, 1.0)
        return {
            **clip,
            "file": name,
            "layout": layout,
            "cwords": renderer_mod.clip_words(words, clip),
            **({"source_link": f"https://youtu.be/{vid}?t={int(clip['start'])}"} if info.get("url") else {}),
        }

    prog(65, f"Vytvářím klipy (0 z {n} hotovo): 0 %")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(work, enumerate(clips)))        # pořadí výsledků zůstává
    if results:
        import renderer
        log(f"Rozložení: {results[0]['layout']}, detekce tváří: {renderer.DETECTOR}, souběžně klipů: {workers}")

    (out_dir / "clips.json").write_text(
        json.dumps({"video": info["title"], "id": vid, "clips": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    if not cfg["keep_source"] and not (vid.startswith("live-") and cfg.get("keep_recording")):
        Path(info["path"]).unlink(missing_ok=True)
        transcript_path(cfg, vid).unlink(missing_ok=True)

    log(f"Hotovo, klipy jsou v: {out_dir}")
    prog(100, "Hotovo")
    return results


def process_video(url, cfg, log=print, progress=None):
    """Celý automatický postup (výběr momentů přes Claude API)."""
    prog = _prog(progress)
    info, transcript = prepare_video(url, cfg, log, progress)

    log("Claude vybírá nejlepší momenty...")
    prog(55, "Vybírám nejlepší momenty" if cfg.get("selection_mode") in ("local", "gemini") else "Claude vybírá nejlepší momenty")
    raw_marks = list(cfg.get("manual_marks") or [])
    if cfg.get("download_section") or cfg.get("whole_clip"):                  # ruční úsek: stažený soubor je právě ten úsek
        raw_marks = [[0.0, float(info.get("duration") or 0) or (transcript.get("duration") or 0)]]
        cfg = dict(cfg, marks_only=True)
    marks = [float(m) for m in raw_marks if not isinstance(m, (list, tuple))]
    ranges = [(float(m[0]), float(m[1])) for m in raw_marks if isinstance(m, (list, tuple)) and len(m) == 2 and m[1] > m[0]]
    if cfg.get("marks_only"):
        clips = []                       # jen ruční značky, automatický výběr se přeskočí
    elif cfg.get("selection_mode") == "gemini":
        from localselect import select_local
        try:
            from geminiselect import select_gemini
            clips = select_gemini(transcript, cfg, cfg["gemini_key"], log)
        except Exception as e:  # noqa: BLE001
            log(f"Gemini nepomohlo ({e}), vybírám přímo v počítači.")
            clips = select_local(transcript, cfg)
    elif cfg.get("selection_mode") == "local":
        from localselect import select_local
        clips = select_local(transcript, cfg)
    else:
        clips = select_moments(transcript, cfg)
    if marks:                            # ruční značky mají přednost před automatickým výběrem
        from selector import finalize
        dur = transcript.get("duration") or 0
        words = all_words(transcript)
        manual = []
        for m in marks:
            st, en = max(0.0, m - 40), min(dur or m + 10, m + 10)
            near = " ".join(w["w"] for w in words if m - 14 <= w["start"] <= m)
            title = (" ".join(near.split()[:8]).strip(" ,.-") or f"Moment {int(m // 60)}:{int(m % 60):02d}")
            manual.append({"start": st, "end": en, "title": title[:60], "hook": title[:90], "score": 100,
                           "reason": "Ruční značka", "manual": True})
        cfg2 = dict(cfg, min_score=0, clips_per_video=len(marks) + cfg["clips_per_video"],
                    min_clip_seconds=min(cfg["min_clip_seconds"], 12))
        clips = finalize(manual + list(clips), transcript, cfg2)
    if ranges:                           # ruční úseky se použijí přesně tak, jak jsou zadané
        dur = transcript.get("duration") or max(r[1] for r in ranges)
        words = all_words(transcript)
        for a, b in ranges:
            a, b = max(0.0, a), min(dur, b)
            if b - a < 3:
                continue
            clips = [c for c in clips if min(c["end"], b) - max(c["start"], a) < 0.3 * (c["end"] - c["start"])]
            near = " ".join(w["w"] for w in words if a <= w["start"] <= b)
            title = " ".join(near.split()[:8]).strip(" ,.-") or f"Úsek {int(a // 60)}:{int(a % 60):02d}"
            clips.append({"start": round(a, 2), "end": round(b, 2), "title": title[:60], "hook": title[:90],
                          "score": 100, "reason": "Ruční úsek", "manual": True})
        clips.sort(key=lambda c: c["start"])
    if not clips:
        log("Nenalezeny žádné vhodné momenty.")
        prog(100, "Hotovo (žádné vhodné momenty)")
        return []
    return render_clips(info, transcript, clips, cfg, log, progress)
