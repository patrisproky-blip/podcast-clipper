"""Načítání konfigurace z config.yaml (s výchozími hodnotami)."""
from pathlib import Path

import yaml

DEFAULTS = {
    "language": "cs",              # "cs", "en", ... nebo "auto"
    "whisper_model": "auto",       # "auto" vybere model podle výkonu a délky videa; jinak turbo, medium, small, base, large-v3
    "max_transcribe_minutes": 45,  # u režimu auto: nejdelší přijatelná doba přepisu
    "whisper_device": "cpu",       # sestavená aplikace neobsahuje ovladače grafické karty
    "whisper_compute_type": "int8",
    "selection_mode": "manual",    # "manual" = ručně přes chat Claude (zdarma), "api" = automaticky přes API
    "clip_style": "general",       # "general", "thisorthat" (hra To nebo to) nebo "stream"
    "photo_source": "web",         # fotky ve videích To nebo to: "web" (vyhledávání obrázků), "pixabay" (klíč) nebo "none"
    "encoder": "cpu",              # cpu | gpu | auto (AMD AMF, s automatickým návratem na CPU)
    "layout_mode": "speaker",      # speaker = jeden záběr, split = dva lidé pod sebou, stream = hra nahoře a kamera dole
    "stream_cam_corner": "br",
    "stream_cam_size": 26,
    "claude_model": "claude-sonnet-5-5",
    "clips_per_video": 6,
    "min_clip_seconds": 25,
    "max_clip_seconds": 75,
    "chunk_minutes": 30,           # po kolika minutách se přepis posílá Claudovi
    "video_max_height": 1080,
    "min_video_minutes": 10,       # kratší videa (shorts, trailery) se přeskočí
    "keep_source": False,          # ponechat stažené původní video
    "output_dir": "output",
    "work_dir": "work",
    "state_file": "state.json",
    "subtitles": {
        "size": 78,
        "uppercase": False,
        "words_per_line": 3,
        "style": "karaoke",           # karaoke | box | plain | word
        "highlight_color": "FFD400",  # RGB hex aktuálně vyslovovaného slova
        "emphasis": True,             # klíčové slovo (číslo, dlouhé slovo) v každé skupině titulků dostane vlastní barvu
        "emphasis_color": "5CE1FF",
        "hook_overlay": False,        # úvodní nadpis nahoře v prvních vteřinách klipu (ve výchozím stavu vypnuto)
    },
}


def load(path="config.yaml"):
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    p = Path(path)
    if p.exists():
        user = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg
