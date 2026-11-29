"""Renders a 9:16 short: layout + word-by-word captions + hook title + loudness normalisation.

Captions are drawn with Pillow into transparent PNG "states" (one per highlighted word) and laid over the
video with ffmpeg's overlay filter, so it works with any ffmpeg build (no libass/freetype needed).
"""
from __future__ import annotations

import functools
import logging
import platform
import re
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("render")

FONT_DIRS = [Path.home() / "Library/Fonts", Path("/Library/Fonts"), Path("/System/Library/Fonts"),
             Path("/System/Library/Fonts/Supplemental"), Path("/opt/homebrew/share/fonts"),
             Path("/usr/share/fonts"), Path.home() / ".fonts"]
FALLBACKS = ["Montserrat-ExtraBold", "Montserrat-Black", "Montserrat[wght]", "Montserrat",
             "Arial Black", "ArialBlack", "DejaVuSans-Bold", "Arial Bold", "Arial"]
EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️‍]+")


def _norm(x: str) -> str:
    return re.sub(r"[\s\-_]", "", x.lower())


@functools.lru_cache(maxsize=None)
def find_font_file(preferred: str) -> tuple[str, str]:
    """Returns (path, variation_name) for the best available bold font."""
    files = [f for d in FONT_DIRS if d.exists() for f in d.rglob("*") if f.suffix.lower() in (".ttf", ".otf")]
    for want in [preferred.replace(" ", "-"), preferred, *FALLBACKS]:
        w = _norm(want)
        for f in files:
            if _norm(f.stem) == w or (_norm(f.stem).startswith(w) and len(w) > 6):
                var = "ExtraBold" if "[wght]" in f.stem or f.stem.lower() == "montserrat" else ""
                return str(f), var
    return "", ""


def pick_font(preferred: str) -> str:
    path, var = find_font_file(preferred)
    return (Path(path).stem + (f" ({var})" if var else "")) if path else "Pillow default"


@functools.lru_cache(maxsize=64)
def _font(preferred: str, size: int):
    path, var = find_font_file(preferred)
    if not path:
        return ImageFont.load_default(size=size)
    f = ImageFont.truetype(path, size)
    if var:
        try:
            f.set_variation_by_name(var)
        except Exception:
            try:
                f.set_variation_by_axes([800])
            except Exception:
                pass
    return f


@functools.lru_cache(maxsize=None)
def _ffmpeg_encoders() -> str:
    return subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout


def video_encoder_args(encoder: str, crf: int, preset: str, vt_bitrate: str) -> tuple[str, ...]:
    enc = _ffmpeg_encoders()
    if encoder == "auto":
        if platform.system() == "Darwin" and "h264_videotoolbox" in enc:
            encoder = "h264_videotoolbox"
        elif "libx264" in enc:
            encoder = "libx264"
        else:
            encoder = "h264_videotoolbox" if "h264_videotoolbox" in enc else "mpeg4"
    if encoder == "h264_videotoolbox":
        return ("-c:v", "h264_videotoolbox", "-b:v", vt_bitrate, "-maxrate", "10M", "-bufsize", "16M",
                "-profile:v", "high", "-allow_sw", "1")
    if encoder == "libx264":
        return ("-c:v", "libx264", "-preset", preset, "-crf", str(crf))
    return ("-c:v", encoder, "-q:v", "3")


UPLOAD_MAX_MB = 70   # TikTok uploads over ~80 MB kept failing part-way; the platforms re-compress far lower anyway


def upload_copy(path: Path) -> Path:
    """The file to upload: the clip itself, or for a clip over UPLOAD_MAX_MB a lighter copy made once
    (6 Mbps, same picture and sound) so big uploads don't fail half-way."""
    path = Path(path)
    if not path.exists() or path.stat().st_size <= UPLOAD_MAX_MB * 1e6:
        return path
    small = path.with_name(path.stem + ".upload.mp4")
    if small.exists() and small.stat().st_mtime >= path.stat().st_mtime:
        return small
    v = (("-c:v", "libx264", "-preset", "veryfast", "-b:v", "6M", "-maxrate", "8M", "-bufsize", "12M")
         if "libx264" in _ffmpeg_encoders() else
         ("-c:v", "h264_videotoolbox", "-b:v", "6M", "-maxrate", "8M", "-bufsize", "12M", "-allow_sw", "1"))
    tmp = small.with_suffix(".tmp.mp4")
    try:
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(path), *v, "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart", "-c:a", "copy", str(tmp)], check=True, timeout=600)
        tmp.replace(small)
        log.info("upload copy for %s: %.0f MB → %.0f MB", path.name, path.stat().st_size / 1e6,
                 small.stat().st_size / 1e6)
        return small
    except Exception as e:
        log.warning("could not make a lighter upload copy of %s (%s); uploading the original", path.name, e)
        tmp.unlink(missing_ok=True)
        return path


def small_encoder_args(bitrate: str) -> tuple[str, ...]:
    """For previews / scratch files: x264 if present, else hardware at a fixed bitrate."""
    if "libx264" in _ffmpeg_encoders():
        return ("-c:v", "libx264", "-preset", "veryfast", "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", "4M")
    return ("-c:v", "h264_videotoolbox", "-b:v", bitrate, "-allow_sw", "1")


# ───────────────────────── caption drawing ─────────────────────────
def _wrap(draw, words, font, max_w, space):
    lines, cur, cur_w = [], [], 0
    for i, w in enumerate(words):
        ww = draw.textlength(w, font=font)
        if cur and cur_w + space + ww > max_w:
            lines.append(cur)
            cur, cur_w = [], 0
        cur.append(i)
        cur_w += (space if len(cur) > 1 else 0) + ww
    if cur:
        lines.append(cur)
    return lines


def _draw_caption(img, words, hi, font_name, size, W, cy, hl_color):
    d = ImageDraw.Draw(img)
    base, big = _font(font_name, size), _font(font_name, int(size * 1.12))
    stroke = max(4, size // 11)
    space = d.textlength(" ", font=base)
    lines = _wrap(d, words, base, W - 120, space)
    line_h = int(size * 1.18)
    y0 = cy - (len(lines) * line_h) // 2
    for li, idxs in enumerate(lines):
        widths = [d.textlength(words[i], font=big if i == hi else base) for i in idxs]
        x = (W - (sum(widths) + space * (len(idxs) - 1))) / 2
        y = y0 + li * line_h + line_h // 2
        for i, wpx in zip(idxs, widths):
            f = big if i == hi else base
            d.text((x, y), words[i], font=f, anchor="lm", fill=hl_color if i == hi else (255, 255, 255, 255),
                   stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
            x += wpx + space


def _draw_hook(img, text, font_name, W, cy):
    d = ImageDraw.Draw(img)
    size = int(W * 0.066)
    f = _font(font_name, size)
    words = text.split()
    lines = _wrap(d, words, f, W - 220, d.textlength(" ", font=f))
    texts = [" ".join(words[i] for i in l) for l in lines]
    line_h = int(size * 1.22)
    box_w = max(d.textlength(t, font=f) for t in texts) + 70
    box_h = line_h * len(texts) + 40
    x0, y0 = (W - box_w) / 2, cy - box_h / 2
    d.rounded_rectangle([x0, y0, x0 + box_w, y0 + box_h], radius=22, fill=(255, 255, 255, 245))
    for i, t in enumerate(texts):
        d.text((W / 2, y0 + 20 + i * line_h + line_h / 2), t, font=f, anchor="mm", fill=(0, 0, 0, 255))


STRONG = re.compile(r"\b(mother)?(f[u\*]ck|sh[i\*]t|b[i\*]tch|c[u\*]nt|p[u\*]ssy|wh[o\*]re)(\w*)"
                    r"|\b()(d[i\*]ck)(s|head|heads)?\b", re.IGNORECASE)


def clean(text: str) -> str:
    """Mask strong swearing in text the platforms read (captions, hooks, titles): "fucking" → "f*cking".
    Swearing in on-screen text and titles is what limits ads and recommendations; the audio stays as it is."""
    def mask(m):
        if m.group(2):
            mother, word, rest = m.group(1) or "", m.group(2), m.group(3) or ""
        else:
            mother, word, rest = "", m.group(5), m.group(6) or ""
        for i, ch in enumerate(word):
            if ch.lower() in "aeiou":
                word = word[:i] + "*" + word[i + 1:]
                break
        return mother + word + rest
    return STRONG.sub(mask, text or "")


def build_caption_track(words, clip_dur, hook, cfg_r, W, H, caption_y, hook_y, work: Path, stem: str) -> Path:
    """Writes PNG states + an ffmpeg concat list; returns the list path."""
    font = cfg_r["font"]
    hl = cfg_r.get("caption_highlight_rgb", [255, 229, 0])
    hl_color = (*hl, 255)
    hook = clean(EMOJI.sub("", hook or "")).strip().upper()
    hook_end = min(float(cfg_r["hook_seconds"]), clip_dur) if hook else 0.0
    mark = cfg_r.get("watermark", "")
    n = max(1, int(cfg_r["caption_words_per_chunk"]))
    toks = [{"w": clean(EMOJI.sub("", w["w"])).upper(), "s": max(0.0, w["s"]), "e": w["e"]} for w in words]
    toks = [t for t in toks if t["w"].strip()]
    chunks = [toks[i:i + n] for i in range(0, len(toks), n)]

    # caption state at each time: (chunk index, highlighted word index) or None
    spans = []
    for ci, ch in enumerate(chunks):
        end = chunks[ci + 1][0]["s"] if ci + 1 < len(chunks) else ch[-1]["e"] + 0.4
        end = min(end, ch[-1]["e"] + 0.8)
        for wi, w in enumerate(ch):
            e = ch[wi + 1]["s"] if wi + 1 < len(ch) else end
            if e > w["s"]:
                spans.append((w["s"], e, (ci, wi)))
    cuts = sorted({0.0, clip_dur, hook_end, *[s for s, _, _ in spans], *[e for _, e, _ in spans]})
    cuts = [c for c in cuts if 0 <= c <= clip_dur]

    def state_at(t):
        cap = next((k for s, e, k in spans if s <= t < e), None)
        return (t < hook_end, cap)

    out_dir = work / f"{stem}_caps"
    out_dir.mkdir(parents=True, exist_ok=True)
    cache: dict = {}
    entries = []
    for a, b in zip(cuts, cuts[1:]):
        if b - a < 0.02:
            continue
        st = state_at((a + b) / 2)
        if entries and entries[-1][0] == st:
            entries[-1][2] += b - a
            continue
        if st not in cache:
            img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            if mark:
                ImageDraw.Draw(img).text((W / 2, H * 0.95), mark, font=_font(font, int(W * 0.03)), anchor="mm",
                                         fill=(255, 255, 255, 140))
            if st[0]:
                _draw_hook(img, hook, font, W, hook_y)
            if st[1]:
                ci, wi = st[1]
                _draw_caption(img, [w["w"] for w in chunks[ci]], wi, font, int(W * 0.085), W, caption_y, hl_color)
            p = out_dir / f"s{len(cache):04d}.png"
            img.save(p, compress_level=1)
            cache[st] = p
        entries.append([st, cache[st], b - a])
    if not entries:
        blank = out_dir / "blank.png"
        Image.new("RGBA", (W, H), (0, 0, 0, 0)).save(blank)
        entries = [[None, blank, clip_dur]]
    lst = work / f"{stem}_caps.txt"
    lines = ["ffconcat version 1.0"]
    for _st, p, dur in entries:
        lines += [f"file '{p.resolve()}'", f"duration {dur:.3f}"]
    lines.append(f"file '{entries[-1][1].resolve()}'")   # concat demuxer needs the last file twice
    lst.write_text("\n".join(lines) + "\n")
    return lst


# ───────────────────────── layouts ─────────────────────────
def layout_filter(layout: str, W: int, H: int, facecam, zoom: float = 1.3):
    """Returns (filtergraph producing [v], caption_y, hook_y)."""
    if layout == "split" and facecam:
        x, y, w, h = facecam
        top_h = int(H * 0.38) // 2 * 2
        bot_h = H - top_h
        g = (f"[0:v]split=2[c][g];"
             f"[c]crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale={W}:{top_h}:force_original_aspect_ratio=increase,"
             f"crop={W}:{top_h}[cam];"
             f"[g]scale=-2:{bot_h},crop={W}:{bot_h}[game];[cam][game]vstack=inputs=2,setsar=1[v]")
        return g, top_h, int(H * 0.09)
    if layout == "center":
        return f"[0:v]crop=ih*9/16:ih,scale={W}:{H},setsar=1[v]", int(H * 0.70), int(H * 0.12)
    if layout == "fit":   # any shape (phone recordings, screenshots): whole frame visible over a blurred copy
        g = (f"[0:v]split=2[a][b];"
             f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},gblur=sigma=30,"
             f"eq=brightness=-0.12[bg];"
             f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2[fg];"
             f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]")
        return g, int(H * 0.72), int(H * 0.14)
    fg_h = int(W / 16 * 9 * zoom) // 2 * 2
    g = (f"[0:v]split=2[a][b];"
         f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},gblur=sigma=30,eq=brightness=-0.12[bg];"
         f"[b]scale=-2:{fg_h},crop=min(iw\\,{W}):{fg_h}[fg];"
         f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]")
    fg_bottom = (H + fg_h) // 2
    return g, fg_bottom + int(H * 0.09), (H - fg_h) // 2 - int(H * 0.09)


def stack_filter(fr, W: int, H: int):
    """Facecam panel on top, gameplay below, over a blurred copy of the stream. The cam crop is built around
    the streamer's face so the whole face is always in; the gameplay window leaves out the corner where the
    facecam sits (it's already shown above) instead of cutting through it."""
    cam_h = int(H * 0.36) // 2 * 2
    x, y, w, h = fr.cam_box(W / cam_h)
    zoom, xoff = fr.game_window()
    vis = 1 / zoom
    game_h = int(W * fr.src_h / (vis * fr.src_w)) // 2 * 2
    top = int(H * 0.09) // 2 * 2
    if top + cam_h + game_h > H:
        top = max(0, H - cam_h - game_h) // 2 * 2
    g = (f"[0:v]split=3[a][c][g];"
         f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},gblur=sigma=30,eq=brightness=-0.15[bg];"
         f"[c]crop=iw*{w:.4f}:ih*{h:.4f}:iw*{x:.4f}:ih*{y:.4f},scale={W}:{cam_h}:flags=lanczos,setsar=1[cam];"
         f"[g]crop=iw*{vis:.4f}:ih:iw*{xoff:.4f}:0,scale={W}:{game_h}:flags=lanczos,setsar=1[game];"
         f"[bg][cam]overlay=0:{top}[t1];[t1][game]overlay=0:{top + cam_h},setsar=1[v]")
    seam = top + cam_h
    return g, seam, seam + int(game_h * 0.55)


def choose_layout(src: Path, start: float, end: float, streamer_cfg, W: int, H: int):
    """(filtergraph, caption_y, hook_y, name). "auto" (and the old "blur") finds the facecam in this clip:
    facecam over gameplay → stacked; otherwise the whole frame is shown, nothing cut off."""
    lay = (streamer_cfg.layout or "auto").lower()
    if lay in ("split", "center") or (lay != "fit" and streamer_cfg.facecam):
        return (*layout_filter(lay if lay != "auto" else "split", W, H, streamer_cfg.facecam), lay)
    if lay in ("auto", "blur", "stack"):
        from .framing import detect
        fr = detect(src, start, end)
        if fr and fr.kind == "cam":
            return (*stack_filter(fr, W, H), "stack")
    return (*layout_filter("fit", W, H, None), "fit")


def render_clip(src: Path, start: float, end: float, words: list, hook: str, streamer_cfg, cfg_r,
                out: Path, preview: Path, work: Path) -> Path:
    W, H = cfg_r["width"], cfg_r["height"]
    dur = end - start
    rel = [{"w": w["w"], "s": round(w["s"] - start, 2), "e": round(w["e"] - start, 2)} for w in words]
    graph, cap_y, hook_y, used = choose_layout(src, start, end, streamer_cfg, W, H)
    log.info("layout for %s: %s", out.name, used)
    caps = build_caption_track(rel, dur, hook, cfg_r, W, H, cap_y, hook_y, work, out.stem)
    graph += ";[1:v]format=rgba[cap];[v][cap]overlay=0:0:eof_action=pass:format=auto,format=yuv420p[vo]"
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(src.resolve()),
           "-f", "concat", "-safe", "0", "-i", str(caps.resolve()),
           "-filter_complex", graph, "-map", "[vo]", "-map", "0:a:0?", "-t", f"{dur:.2f}",
           "-af", "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000",
           *video_encoder_args(cfg_r.get("encoder", "auto"), cfg_r["crf"], cfg_r["preset"],
                               cfg_r.get("videotoolbox_bitrate", "10M")),
           "-r", "30", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out.resolve())]
    subprocess.run(cmd, check=True)
    # Discord-friendly preview (bots without Nitro-boosted servers: 10 MB upload limit)
    budget_kbps = int(9_000_000 * 8 / max(dur, 1) / 1000) - 110
    for kbps in (min(1800, budget_kbps), int(budget_kbps * 0.7), int(budget_kbps * 0.5)):
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(out), "-vf", "scale=540:960",
                        *small_encoder_args(f"{max(kbps, 250)}k"), "-c:a", "aac", "-b:a", "96k",
                        "-movflags", "+faststart", str(preview)], check=True)
        if preview.stat().st_size < 9_500_000:
            break
    return out


# ───────────────────────── campaign disclosure + your own videos ─────────────────────────
def _draw_disclosure(text: str, font_name: str, W: int, H: int) -> Image.Image:
    """A small dark label near the top: 'Paid partnership' style, readable but out of the way."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    f = _font(font_name, int(W * 0.04))
    tw = d.textlength(text, font=f)
    pad_x, pad_y, h = 28, 16, int(W * 0.04 * 1.3)
    x0, y0 = (W - tw) / 2 - pad_x, H * 0.045
    d.rounded_rectangle([x0, y0, x0 + tw + 2 * pad_x, y0 + h + 2 * pad_y], radius=18, fill=(0, 0, 0, 190))
    d.text((W / 2, y0 + pad_y + h / 2), text, font=f, anchor="mm", fill=(255, 255, 255, 255))
    return img


def add_disclosure(src: Path, out: Path, text: str, seconds: float, cfg_r, work: Path) -> Path:
    """Copy of a rendered clip with an on-screen disclosure for the first few seconds (campaign briefs ask
    for the disclosure at the start of the video). Audio is copied untouched."""
    W, H = cfg_r["width"], cfg_r["height"]
    png = work / f"{out.stem}_disclosure.png"
    _draw_disclosure(EMOJI.sub("", text).strip(), cfg_r["font"], W, H).save(png)
    graph = (f"[1:v]format=rgba[d];[0:v][d]overlay=0:0:enable='lt(t,{float(seconds):.2f})':format=auto,"
             f"format=yuv420p[vo]")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src.resolve()), "-loop", "1", "-i", str(png.resolve()),
                    "-filter_complex", graph, "-map", "[vo]", "-map", "0:a:0?", "-shortest",
                    *video_encoder_args(cfg_r.get("encoder", "auto"), cfg_r["crf"], cfg_r["preset"],
                                        cfg_r.get("videotoolbox_bitrate", "10M")),
                    "-r", "30", "-c:a", "copy", "-movflags", "+faststart", str(out.resolve())], check=True)
    return out


def probe(src: Path) -> dict:
    """Duration and frame size of a video file."""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height:format=duration", "-of", "json", str(src)],
                       capture_output=True, text=True, check=True)
    j = __import__("json").loads(r.stdout)
    st = (j.get("streams") or [{}])[0]
    return {"duration": float((j.get("format") or {}).get("duration") or 0), "width": int(st.get("width") or 0),
            "height": int(st.get("height") or 0)}


def layout_for(src_info: dict) -> str:
    """Upright phone recordings fill the frame; landscape video sits on a blurred copy of itself."""
    w, h = src_info.get("width") or 16, src_info.get("height") or 9
    return "fit" if w / h <= 0.75 else "blur"
