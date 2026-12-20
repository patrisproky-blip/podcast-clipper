"""Render klipu: střih, svislý formát 9:16 se sledováním tváří a vypálené titulky."""
import bisect
import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from platform_utils import ffmpeg_path, hidden_subprocess_kwargs, resource

OUT_W, OUT_H = 1080, 1920
FONT_PATH = resource("assets", "DejaVuSansCondensed-Bold.ttf")  # přibalené písmo, umí češtinu


def _ffmpeg(args):
    res = subprocess.run(
        [ffmpeg_path(), "-y", "-loglevel", "error", *args],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        **hidden_subprocess_kwargs(),
    )
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg selhal: {res.stderr.strip()[-300:]}")


_ENC_CACHE = {}


def gpu_encoder_ok():
    """Zkusí 1s zkušební kódování přes AMD AMF; výsledek se pamatuje."""
    if "amf" not in _ENC_CACHE:
        ok = False
        try:
            r = subprocess.run(
                [ffmpeg_path(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=720x1280:d=1:r=30",
                 "-c:v", "h264_amf", "-quality", "quality", "-rc", "cqp", "-qp_i", "20", "-qp_p", "22",
                 "-pix_fmt", "yuv420p", "-f", "null", "-"],
                capture_output=True, text=True, timeout=30, **hidden_subprocess_kwargs())
            ok = r.returncode == 0
        except Exception:
            ok = False
        _ENC_CACHE["amf"] = ok
    return _ENC_CACHE["amf"]


def video_encoder_args(mode):
    """mode: auto|cpu|gpu. GPU (AMF) jen když zkouška projde, jinak vždy CPU x264."""
    if mode in ("auto", "gpu") and gpu_encoder_ok():
        return ["-c:v", "h264_amf", "-quality", "quality", "-rc", "cqp", "-qp_i", "20", "-qp_p", "22", "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "faster", "-crf", "18", "-pix_fmt", "yuv420p"]


def cut_segment(src, start, end, dst):
    _ffmpeg([
        "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{end - start:.3f}",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "14", "-g", "30",   # jen mezisoubor: rychle, ne malé
        "-c:a", "aac", "-b:a", "192k", str(dst),
    ])


# ---------------------------------------------------------------- detekce tváří

DETECTOR = "žádný"          # který detektor se naposledy použil (do podrobností úlohy)
YUNET_MODEL = resource("assets", "face_detection_yunet_2023mar.onnx")


def _yunet():
    """Přesnější detektor tváří YuNet (model se stáhne při sestavení). Když chybí nebo selže, použije se Haar."""
    try:
        if YUNET_MODEL.exists() and hasattr(cv2, "FaceDetectorYN") and YUNET_MODEL.stat().st_size > 50_000:
            return cv2.FaceDetectorYN.create(str(YUNET_MODEL), "", (640, 360), 0.6, 0.3, 500)
    except Exception:  # noqa: BLE001
        pass
    return None


class _SeqReader:
    """Čte vybrané snímky popořadě (grab) místo skákání na klíčové snímky, což je při analýze mnohem rychlejší."""

    def __init__(self, cap):
        self.cap, self.pos = cap, 0

    def frame_at(self, i):
        if i < self.pos:
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, i)
            self.pos = i
        while self.pos < i:
            if not self.cap.grab():
                return None
            self.pos += 1
        ok, fr = self.cap.read()
        self.pos += 1
        return fr if ok else None


def analyze_faces(cap, fps, n_frames, step_s=0.5):
    global DETECTOR
    W = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    H = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    det = _yunet()
    if det is not None:
        scale = 640.0 / W
        sh = int(H * scale)
        step = max(1, int(fps * step_s))
        times, faces_per = [], []
        try:
            det.setInputSize((640, sh))
            gap = max(1, int(fps * 0.12))        # druhý snímek pro měření pohybu úst
            reader = _SeqReader(cap)
            for i in range(0, n_frames, step):
                fr = reader.frame_at(i)
                if fr is None:
                    break
                small = cv2.resize(fr, (640, sh))
                _, found = det.detect(small)
                acts = [0.0] * (0 if found is None else len(found))
                if found is not None and len(found) >= 2:
                    # kdo mluví: u kterého obličeje se nejvíc mění spodní polovina (ústa) mezi dvěma snímky
                    fr2 = reader.frame_at(i + gap)
                    if fr2 is not None:
                        g1 = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
                        g2 = cv2.cvtColor(cv2.resize(fr2, (640, sh)), cv2.COLOR_BGR2GRAY).astype(np.float32)
                        for k, f in enumerate(found):
                            x0, y0, fw, fh = [int(max(0, v)) for v in f[:4]]
                            ya = y0 + int(fh * 0.55)
                            if fw > 8 and fh > 8:
                                acts[k] = float(np.abs(g1[ya:y0 + fh, x0:x0 + fw] - g2[ya:y0 + fh, x0:x0 + fw]).mean())
                faces_per.append([] if found is None else
                                 [((f[0] + f[2] / 2) / scale, (f[1] + f[3] / 2) / scale, f[2] / scale, acts[k])
                                  for k, f in enumerate(found)])
                times.append(i / fps)
            DETECTOR = "YuNet"
            return times, faces_per
        except Exception:  # noqa: BLE001
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)   # selhalo: pokračuje se klasickým detektorem
    DETECTOR = "Haar"
    if not hasattr(cv2, "CascadeClassifier"):
        # OpenCV 5 detektor tváří nemá; střih se udělá na střed obrazu.
        print("Upozornění: tato verze OpenCV nemá detektor tváří (nainstaluj opencv-python-headless<5). "
              "Klip bude oříznut na střed.")
        return [], []
    cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    if cascade.empty():
        print("Upozornění: soubor detektoru tváří se nenačetl. Klip bude oříznut na střed.")
        return [], []
    scale = 640.0 / W
    step = max(1, int(fps * step_s))
    times, faces_per = [], []
    reader = _SeqReader(cap)
    for i in range(0, n_frames, step):
        fr = reader.frame_at(i)
        if fr is None:
            break
        small = cv2.resize(fr, (640, int(H * scale)))
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        found = cascade.detectMultiScale(gray, 1.1, 6, minSize=(40, 40))
        faces_per.append([((x + w / 2) / scale, (y + h / 2) / scale, w / scale) for x, y, w, h in found])
        times.append(i / fps)
    return times, faces_per


def choose_layout(faces_per, W):
    if not faces_per:
        return "single"
    two = 0
    for f in faces_per:
        if len(f) >= 2:
            xs = sorted(c[0] for c in f)
            if xs[-1] - xs[0] > 0.25 * W:
                two += 1
    return "split" if two / len(faces_per) > 0.5 else "single"


def _smooth(vals, default):
    v = np.array([np.nan if x is None else x for x in vals], dtype=float)
    if len(v) == 0 or np.all(np.isnan(v)):
        return np.full(max(len(v), 1), float(default))
    idx = np.where(~np.isnan(v))[0]
    v = np.interp(np.arange(len(v)), idx, v[idx])
    k = 5
    pad = np.pad(v, (k // 2, k // 2), mode="edge")
    med = np.array([np.median(pad[i:i + k]) for i in range(len(v))])
    out = np.empty_like(med)
    out[0] = med[0]
    for i in range(1, len(med)):
        out[i] = out[i - 1] + 0.35 * (med[i] - out[i - 1])
    return out


def _follow_speaker(faces_per, W):
    """Střed záběru pro každý vzorek. Když jsou v záběru dva lidé, kamera zůstává u toho, kdo mluví.
    Přepne se až když druhý mluví výrazně víc po dobu aspoň dvou vzorků (žádné poskakování)."""
    out, cur, streak = [], None, 0
    for f in faces_per:
        if not f:
            out.append(None)
            continue
        biggest = max(f, key=lambda c: c[2])
        if len(f) < 2 or all(len(c) < 4 for c in f):
            cur, streak = biggest[0], 0
            out.append(cur)
            continue
        act = lambda c: c[3] if len(c) > 3 else 0.0  # noqa: E731
        best = max(f, key=act)
        here = min(f, key=lambda c: abs(c[0] - cur)) if cur is not None else None
        if here is None or abs(here[0] - cur) > 0.2 * W:
            cur, streak = (best if act(best) > 0 else biggest)[0], 0
        elif best is not here and act(best) > 1.6 * act(here) + 0.5:
            streak += 1
            if streak >= 2:
                cur, streak = best[0], 0
            else:
                cur = here[0]
        else:
            cur, streak = here[0], 0
        out.append(cur)
    return out


def build_tracks(times, faces_per, W, layout):
    """Vrátí funkci t -> (cx,) pro single, resp. (cx_left, cx_right) pro split."""
    t = np.array(times if times else [0.0])
    if layout == "single":
        raw = _follow_speaker(faces_per, W)
        s = _smooth(raw, W / 2)
        return lambda x: (float(np.interp(x, t[: len(s)], s)),)
    left, right = [], []
    for f in faces_per:
        xs = sorted(c[0] for c in f)
        if len(xs) >= 2 and xs[-1] - xs[0] > 0.25 * W:
            left.append(xs[0]); right.append(xs[-1])
        elif len(xs) == 1:
            (left if xs[0] < W / 2 else right).append(xs[0])
            (right if xs[0] < W / 2 else left).append(None)
        else:
            left.append(None); right.append(None)
    sl, sr = _smooth(left, W * 0.27), _smooth(right, W * 0.73)
    return lambda x: (float(np.interp(x, t[: len(sl)], sl)), float(np.interp(x, t[: len(sr)], sr)))


def _crop(frame, cx, cw):
    W = frame.shape[1]
    x = int(min(max(cx - cw / 2, 0), W - cw))
    return frame[:, x:x + cw]


def _resize_sharp(img, w, h):
    """Zvětšení/zmenšení s jemným doostřením (výřez z 16:9 se zvětšuje a bez doostření je měkký)."""
    up = w / max(1, img.shape[1])
    out = cv2.resize(img, (w, h), interpolation=cv2.INTER_CUBIC if up > 1 else cv2.INTER_AREA)
    if up > 1.15:
        out = cv2.addWeighted(out, 1.35, cv2.GaussianBlur(out, (0, 0), 1.0), -0.35, 0)
    return out


def _compose(frame, layout, centers, vh=OUT_H):
    H, W = frame.shape[:2]
    if layout == "single":
        cw = min(W, int(H * OUT_W / vh))
        return _resize_sharp(_crop(frame, centers[0], cw), OUT_W, vh)
    half = vh // 2
    cw = min(W, int(H * OUT_W / half))
    top = _resize_sharp(_crop(frame, centers[0], cw), OUT_W, half)
    bot = _resize_sharp(_crop(frame, centers[1], cw), OUT_W, vh - half)
    return np.vstack([top, bot])


STREAM_SPLIT = 1000   # výška, kde končí hra a začíná kamera


def _cam_box(W, H, cfg):
    """Obdélník s kamerou ve zdrojovém obrazu podle nastavení (roh a šířka v procentech)."""
    cw = int(W * max(10, min(50, int(cfg.get("stream_cam_size", 26)))) / 100)
    ch = int(cw * 0.75)
    corner = cfg.get("stream_cam_corner", "br")
    x = W - cw if corner in ("br", "tr") else 0
    y = H - ch if corner in ("br", "bl") else 0
    return x, y, cw, min(ch, H)


def detect_stream_layout(path):
    """Zjistí z pár snímků, kde je ve streamu kamera. Vrátí {"corner": br|bl|tr|tl|none|speaker, "size": %}.
    speaker = obličej přes celý obraz (povídání), none = žádná kamera (jen hra)."""
    cap = cv2.VideoCapture(str(path))
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        W = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        H = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if n <= 0 or W <= 0:
            return {"corner": "br", "size": 26}
        # snímky z různých míst záznamu (ne jen z úvodu), asi 14 vzorků
        step_s = max(0.5, n / fps / 14)
        times, faces_per = analyze_faces(cap, fps, n, step_s=step_s)
    finally:
        cap.release()
    total = max(1, len(times))
    hits, widths, big = {}, {}, 0
    for faces in faces_per:
        seen = set()
        for cx, cy, fw, *_ in faces:
            nx, ny, rw = cx / W, cy / H, fw / W
            if rw > 0.2:
                big += 1
                continue
            if (nx < 0.38 or nx > 0.62) and (ny < 0.38 or ny > 0.62):
                c = ("t" if ny < 0.5 else "b") + ("l" if nx < 0.5 else "r")
                if c not in seen:
                    seen.add(c)
                    hits[c] = hits.get(c, 0) + 1
                    widths.setdefault(c, []).append(rw)
    if hits:
        c = max(hits, key=hits.get)
        if hits[c] >= 0.35 * total:
            ws = sorted(widths[c])
            size = int(max(16, min(40, ws[len(ws) // 2] * 100 * 2.4)))
            return {"corner": c, "size": size}
    if big >= 0.35 * total:
        return {"corner": "speaker", "size": 26}
    return {"corner": "none", "size": 26}


def _compose_stream(frame, cfg, vh=OUT_H):
    """Hra nahoře (na šířku, s rozmazaným pozadím), kamera dole (oříznutý výřez ze zdrojového obrazu)."""
    H, W = frame.shape[:2]
    cw = min(W, int(H * OUT_W / vh))
    x0 = (W - cw) // 2
    small = cv2.resize(frame[:, x0:x0 + cw], (54, max(8, int(54 * vh / OUT_W))), interpolation=cv2.INTER_AREA)
    bg = cv2.resize(cv2.GaussianBlur(small, (0, 0), 3), (OUT_W, vh), interpolation=cv2.INTER_LINEAR)
    bg = (bg * 0.55).astype(np.uint8)

    split = int(STREAM_SPLIT * vh / OUT_H)
    gh = int(OUT_W * H / W)
    game = cv2.resize(frame, (OUT_W, gh), interpolation=cv2.INTER_AREA)
    if cfg.get("stream_cam_corner") == "none":      # bez kamery: hra uprostřed celé výšky
        gy = max(0, (vh - gh) // 2)
        bg[gy:gy + gh] = game[: vh - gy]
        return bg
    gy = max(0, (split - gh) // 2)
    bg[gy:gy + gh] = game[: vh - gy]

    cx, cy, bw, bh = _cam_box(W, H, cfg)
    cam = frame[cy:cy + bh, cx:cx + bw]
    area_h = vh - split
    k = max(OUT_W / cam.shape[1], area_h / cam.shape[0])
    cam = cv2.resize(cam, (int(cam.shape[1] * k) + 1, int(cam.shape[0] * k) + 1), interpolation=cv2.INTER_CUBIC)
    ox, oy = (cam.shape[1] - OUT_W) // 2, (cam.shape[0] - area_h) // 2
    bg[split:] = cam[oy:oy + area_h, ox:ox + OUT_W]
    cv2.line(bg, (0, split), (OUT_W, split), (0, 0, 0), 6)
    return bg


# ---------------------------------------------------------------- titulky (kreslené Pillow)

def build_caption_states(words, clip_start, clip_end, sc):
    """Vrátí seřazený seznam (start, end, [slova skupiny], index zvýrazněného slova) v čase klipu."""
    ws = [w for w in words if w["start"] >= clip_start - 0.05 and w["end"] <= clip_end + 0.05]
    per = 1 if sc.get("style") == "word" else max(1, int(sc["words_per_line"]))

    groups, cur = [], []
    for w in ws:
        cur.append(w)
        if len(cur) >= per or w["w"].endswith((".", "?", "!")) or sum(len(x["w"]) for x in cur) > 22:
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)

    def clean(txt):
        return txt.upper() if sc["uppercase"] else txt

    states = []
    for g in groups:
        texts = [clean(x["w"]) for x in g]
        emph = _key_word(g) if sc.get("emphasis", True) and sc.get("style", "karaoke") in ("karaoke", "box", "soft", "pill", "neon", "bold") else None
        for j, w in enumerate(g):
            start = w["start"] - clip_start
            end = (g[j + 1]["start"] if j + 1 < len(g) else w["end"] + 0.15) - clip_start
            if end <= start:
                end = start + 0.1
            states.append((start, end, texts, j, emph))
    return states


def _key_word(group):
    """Index nejdůležitějšího slova skupiny: číslo, nebo nejdelší slovo (aspoň 7 písmen). Jinak žádné."""
    best, best_score = None, 0
    for i, w in enumerate(group):
        core = "".join(ch for ch in w["w"] if ch.isalnum())
        score = len(core) + (6 if any(ch.isdigit() for ch in core) else 0)
        if (len(core) >= 7 or any(ch.isdigit() for ch in core)) and score > best_score:
            best, best_score = i, score
    return best


def _hex_to_rgba(h):
    h = str(h).lstrip("#")
    try:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 255)
    except (ValueError, IndexError):
        return (255, 212, 0, 255)


_font_cache = {}


def _font(size):
    if size not in _font_cache:
        _font_cache[size] = ImageFont.truetype(str(FONT_PATH), size)
    return _font_cache[size]


def render_caption(texts, active, sc, emph=None):
    """Nakreslí jeden řádek titulků. Vrátí (BGR*alfa jako uint16, 255-alfa jako uint16)."""
    style = sc.get("style", "karaoke")
    if style == "bold":
        texts = [t.upper() for t in texts]
    size = int(sc["size"] * (1.45 if style == "word" else 1))
    max_w = int(OUT_W * max(0.2, min(1.0, float(sc.get("field_w", 1.0))))) - 120 if sc.get("field_w") else OUT_W - 120
    max_w = max(200, max_w)
    while True:
        font = _font(size)
        space = font.getlength(" ")
        widths = [font.getlength(t) for t in texts]
        total = sum(widths) + space * (len(texts) - 1)
        if total <= max_w or size <= 30:
            break
        size -= 4
    stroke = max(2, round(size * 0.05)) if style == "box" else 0 if style in ("soft", "pill") else max(3, round(size * (0.16 if style == "bold" else 0.09)))
    pad = max(stroke, 6) + (22 if style == "box" else 14 if style == "pill" else 26 if style == "neon" else 10 if style == "soft" else 14 if style in ("retro", "underline") else 8)
    ascent, descent = font.getmetrics()
    img = Image.new("RGBA", (int(total) + 2 * pad, ascent + descent + 2 * pad), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    if style == "box":
        draw.rounded_rectangle([0, 0, img.width - 1, img.height - 1], radius=30, fill=(0, 0, 0, 175))
    hi = (255, 255, 255, 255) if style == "plain" else _hex_to_rgba(sc["highlight_color"])
    x = pad
    emph_col = _hex_to_rgba(sc.get("emphasis_color", "5CE1FF"))
    glow = Image.new("RGBA", img.size, (0, 0, 0, 0)) if style in ("neon", "soft") else None
    gdraw = ImageDraw.Draw(glow) if glow else None
    for k, t in enumerate(texts):
        col = hi if k == active else (emph_col if k == emph else (255, 255, 255, 255))
        if style == "pill" and k == active:     # aktivní slovo na barevném štítku, text tmavý
            draw.rounded_rectangle([x - 6, pad - 6, x + widths[k] + 6, pad + ascent + descent + 6], radius=26, fill=hi)
            draw.text((x, pad), t, font=font, fill=(18, 18, 18, 255))
        elif style == "pill":
            draw.text((x, pad), t, font=font, fill=col, stroke_width=max(3, round(size * 0.08)), stroke_fill=(0, 0, 0, 255))
        elif style == "neon":
            if k == active:
                gdraw.text((x, pad), t, font=font, fill=hi[:3] + (255,), stroke_width=9, stroke_fill=hi[:3] + (255,))
            draw.text((x, pad), t, font=font, fill=(255, 255, 255, 255) if k == active else col,
                      stroke_width=2 if k == active else 0, stroke_fill=hi)
        elif style == "retro":      # tvrdý barevný stín bez rozmazání
            off = max(6, round(size * 0.09))
            draw.text((x + off, pad + off), t, font=font, fill=hi[:3] + (255,) if k == active else (230, 60, 110, 255))
            draw.text((x, pad), t, font=font, fill=(255, 255, 255, 255), stroke_width=max(3, round(size * 0.05)), stroke_fill=(0, 0, 0, 255))
        elif style == "underline":  # aktivní slovo podtržené barevnou čárou
            draw.text((x, pad), t, font=font, fill=(255, 255, 255, 255), stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
            if k == active:
                by = pad + ascent + descent - 2
                draw.rounded_rectangle([x, by, x + widths[k], by + max(8, round(size * 0.1))], radius=6, fill=hi)
        elif style == "outline":    # prázdná písmena jen s obrysem, aktivní slovo vyplněné barvou
            draw.text((x, pad), t, font=font, fill=hi if k == active else (0, 0, 0, 0),
                      stroke_width=max(3, round(size * 0.05)), stroke_fill=(255, 255, 255, 255))
        elif style == "soft":
            gdraw.text((x + 3, pad + 5), t, font=font, fill=(0, 0, 0, 230))
            draw.text((x, pad), t, font=font, fill=col)
        else:
            draw.text((x, pad), t, font=font, fill=col, stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
        x += widths[k] + space
    if glow is not None:
        from PIL import ImageFilter
        blur = glow.filter(ImageFilter.GaussianBlur(9 if style == "neon" else 4))
        img = Image.alpha_composite(blur, img)
    arr = np.asarray(img)
    alpha = arr[..., 3:4].astype(np.uint16)
    bgr = arr[..., 2::-1].astype(np.uint16)
    return bgr * alpha, 255 - alpha


def render_hook(text):
    """Úvodní věta nahoře v klipu: tmavý text na žlutém štítku, zalomený do několika řádků."""
    text = " ".join(str(text).split())
    if len(text) > 110:
        text = text[:107].rstrip(" ,.;:") + "…"
    max_w = OUT_W - 200
    size = 72
    while True:
        font = _font(size)
        lines, cur = [], ""
        for word in text.split():
            trial = (cur + " " + word).strip()
            if font.getlength(trial) <= max_w or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
        if (len(lines) <= 3 and all(font.getlength(x) <= max_w for x in lines)) or size <= 40:
            break
        size -= 4
    ascent, descent = font.getmetrics()
    lh = int((ascent + descent) * 1.08)
    pad = 36
    w = int(max(font.getlength(x) for x in lines)) + 2 * pad
    img = Image.new("RGBA", (w, lh * len(lines) + 2 * pad), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, img.width - 1, img.height - 1], radius=34, fill=(255, 212, 0, 255))
    for i, ln in enumerate(lines):
        d.text((img.width / 2, pad + i * lh), ln, font=font, fill=(15, 15, 15, 255), anchor="ma")
    arr = np.asarray(img)
    alpha = arr[..., 3:4].astype(np.uint16)
    return arr[..., 2::-1].astype(np.uint16) * alpha, 255 - alpha


def blend_hook(frame, premul, inv_alpha, fade=1.0):
    f = max(0.0, min(1.0, fade))
    if f < 1.0:
        premul = (premul * f).astype(np.uint16)
        inv_alpha = (255 - (255 - inv_alpha) * f).astype(np.uint16)
    blend_at(frame, premul, inv_alpha, 230)


def blend_caption(frame, premul, inv_alpha, layout, vh=OUT_H):
    h = premul.shape[0]
    if layout == "stream":
        y0 = STREAM_SPLIT - h // 2
    else:
        y0 = (OUT_H // 2 - h // 2) if layout == "split" else (OUT_H - 430 - h)
    blend_at(frame, premul, inv_alpha, y0)


def blend_at(frame, premul, inv_alpha, y0, x_center=None):
    h, w = premul.shape[:2]
    x0 = (OUT_W - w) // 2 if x_center is None else int(x_center * OUT_W - w / 2)
    xs, ys = max(0, x0), max(0, y0)
    xe, ye = min(OUT_W, x0 + w), min(OUT_H, y0 + h)
    if xe <= xs or ye <= ys:
        return
    p = premul[ys - y0:ye - y0, xs - x0:xe - x0]
    ia = inv_alpha[ys - y0:ye - y0, xs - x0:xe - x0]
    region = frame[ys:ye, xs:xe].astype(np.uint16)
    frame[ys:ye, xs:xe] = ((region * ia + p) // 255).astype(np.uint8)


# ---------------------------------------------------------------- hlavní funkce

def render_clip(src, clip, words, cfg, out_path, on_progress=None):
    out_path = Path(out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        seg = tmp / "seg.mp4"
        cut_segment(src, clip["start"], clip["end"], seg)

        cap = cv2.VideoCapture(str(seg))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        n_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        W = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))

        if cfg.get("layout_mode") == "stream":
            layout, track = "stream", None
        else:
            times, faces_per = analyze_faces(cap, fps, n_frames)
            # výchozí je jeden velký záběr, kamera přejíždí na toho, kdo mluví; dva lidé pod sebou jen na přání
            layout = choose_layout(faces_per, W) if cfg.get("layout_mode") == "split" else "single"
            track = build_tracks(times, faces_per, W, layout)
        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)

        hook_img = None
        if cfg["subtitles"].get("hook_overlay", False) and str(clip.get("hook") or "").strip():
            try:
                hook_img = render_hook(clip["hook"])
            except Exception:  # noqa: BLE001
                hook_img = None
        HOOK_S = 2.8

        vh = OUT_H
        cmd = [
            ffmpeg_path(), "-y", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{OUT_W}x{OUT_H}", "-r", f"{fps:.5f}", "-i", "-",
            "-i", str(seg),
            "-map", "0:v", "-map", "1:a?",
            "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",   # vyrovnaná hlasitost jako na sociálních sítích
            *video_encoder_args(cfg.get("encoder", "cpu")),
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-shortest", "-movflags", "+faststart",
            str(out_path),
        ]
        errlog = open(tmp / "ffmpeg.log", "w+", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=errlog, **hidden_subprocess_kwargs())
        i = 0
        try:
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                t = i / fps
                if layout == "stream":
                    picture = _compose_stream(frame, cfg, vh)
                else:
                    picture = _compose(frame, layout, track(t), vh)
                composed = np.ascontiguousarray(picture)      # titulky se přidávají až po vytvoření klipu (burn_captions)
                if hook_img is not None and t < HOOK_S:
                    blend_hook(composed, hook_img[0], hook_img[1], min(1.0, (HOOK_S - t) / 0.4, 1.0 if t >= 0.12 else t / 0.12))
                proc.stdin.write(composed.tobytes())
                i += 1
                if on_progress and n_frames and i % 15 == 0:
                    on_progress(min(1.0, i / n_frames))
        except BrokenPipeError:
            pass  # ffmpeg skončil předčasně, důvod vyčteme z logu níž
        finally:
            cap.release()
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            code = proc.wait()
        if code != 0:
            errlog.seek(0)
            raise RuntimeError(f"ffmpeg selhal: {errlog.read().strip()[-300:]}")
        errlog.close()
    return layout


def clip_words(words, clip):
    """Slova klipu s časy od začátku klipu (uloží se, aby šly titulky přidat a změnit i později)."""
    out = []
    for w in words:
        if w["start"] >= clip["start"] - 0.05 and w["end"] <= clip["end"] + 0.05:
            out.append({"w": w["w"], "start": round(w["start"] - clip["start"], 2), "end": round(w["end"] - clip["start"], 2)})
    return out


def burn_captions(clean_path, cwords, sc, y_center, out_path, encoder="cpu", on_progress=None, x_center=0.5):
    """Z klipu bez titulků vyrobí kopii s titulky. y_center je svislá poloha středu titulků (0 = nahoře, 1 = dole)."""
    clean_path, out_path = Path(clean_path), Path(out_path)
    cap = cv2.VideoCapture(str(clean_path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    n_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    dur = n_frames / fps if n_frames else 1e9
    states = build_caption_states(cwords, 0.0, dur, sc)
    starts = [s[0] for s in states]
    tmp_out = out_path.with_name(out_path.stem + ".part.mp4")
    cmd = [ffmpeg_path(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{OUT_W}x{OUT_H}",
           "-r", f"{fps:.5f}", "-i", "-", "-i", str(clean_path), "-map", "0:v", "-map", "1:a?",
           *video_encoder_args(encoder), "-c:a", "copy", "-shortest", "-movflags", "+faststart", str(tmp_out)]
    errlog = tempfile.TemporaryFile()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=errlog, **hidden_subprocess_kwargs())
    i, cur_idx, cur_img = 0, -1, None
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if frame.shape[1] != OUT_W or frame.shape[0] != OUT_H:
                frame = cv2.resize(frame, (OUT_W, OUT_H))
            t = i / fps
            k = bisect.bisect_right(starts, t) - 1
            if k >= 0 and t < states[k][1]:
                if k != cur_idx:
                    cur_img = render_caption(states[k][2], states[k][3], sc, states[k][4])
                    cur_idx = k
                y0 = int(max(0.0, min(1.0, y_center)) * OUT_H - cur_img[0].shape[0] / 2)
                blend_at(frame, cur_img[0], cur_img[1], y0, x_center)
            proc.stdin.write(np.ascontiguousarray(frame).tobytes())
            i += 1
            if on_progress and n_frames and i % 15 == 0:
                on_progress(min(1.0, i / n_frames))
    except BrokenPipeError:
        pass
    finally:
        cap.release()
        try:
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        code = proc.wait()
    if code != 0:
        errlog.seek(0)
        tmp_out.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg selhal: {errlog.read().decode('utf-8', 'replace').strip()[-300:]}")
    tmp_out.replace(out_path)
