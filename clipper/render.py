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


def upload_image(path: Path, work: Path) -> Path:
    """The photo to upload: every platform takes JPEG, so anything else is converted (rotation applied)."""
    from PIL import ImageOps
    path = Path(path)
    if path.suffix.lower() in (".jpg", ".jpeg"):
        return path
    out = work / f"{path.stem}.upload.jpg"
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im).convert("RGBA")
        flat = Image.new("RGB", im.size, (255, 255, 255))
        flat.paste(im, mask=im.getchannel("A"))
        flat.save(out, "JPEG", quality=95)
    return out


def upload_copy(path: Path, work: Path) -> Path:
    """The video to upload: the file itself when it's an mp4 under UPLOAD_MAX_MB, else an mp4 copy made once in
    data/work (6 Mbps, same picture and sound), so big uploads don't fail half-way."""
    path = Path(path)
    if path.suffix.lower() == ".mp4" and path.stat().st_size <= UPLOAD_MAX_MB * 1e6:
        return path
    small = work / f"{path.stem}.upload.mp4"
    if small.exists() and small.stat().st_mtime >= path.stat().st_mtime:
        return small
    v = (("-c:v", "libx264", "-preset", "veryfast", "-b:v", "6M", "-maxrate", "8M", "-bufsize", "12M")
         if "libx264" in _ffmpeg_encoders() else
         ("-c:v", "h264_videotoolbox", "-b:v", "6M", "-maxrate", "8M", "-bufsize", "12M", "-allow_sw", "1"))
    tmp = small.with_suffix(".tmp.mp4")
    try:
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(path), *v, "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart", "-c:a", "aac", "-b:a", "192k", str(tmp)], check=True, timeout=3600)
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
def layout_filter(layout: str, W: int, H: int):
    """(filtergraph producing [v], caption_y, hook_y). fit = whole picture over a blurred copy; fill = cropped to
    fill the screen."""
    if layout == "fill":
        return (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1[v]",
                int(H * 0.72), int(H * 0.14))
    return (f"[0:v]split=2[a][b];"
            f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},gblur=sigma=30,"
            f"eq=brightness=-0.12[bg];"
            f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]", int(H * 0.72), int(H * 0.14))


# ───────────────────────── the ending ─────────────────────────
ENDING = ("What should we make next?", "Follow for more")   # used when nothing better was written for the video
ENDING_FONT = Path(__file__).parent / "static" / "ending.ttf"


def has_ending(file) -> bool:
    """Videos that already carry the ending are named ..._end, so it is never added twice."""
    return Path(file).stem.endswith("_end")


def clean_ending(question, follow) -> tuple[str, str] | None:
    """The two lines as they'll be drawn, or None when both are empty."""
    q, f = (re.sub(r"\s+", " ", clean(EMOJI.sub("", str(t or "")))).strip()[:60] for t in (question, follow))
    return (q, f) if q or f else None


def draw_ending(ending: tuple[str, str], W: int, H: int, out: Path) -> Path:
    """A see-through picture of the question with the follow line in a red bar under it."""
    img = Image.new("RGBA", (W, H))
    d, tall = ImageDraw.Draw(img), H > W

    def fitted(text, size):
        while size > 10 and d.textlength(text, font=ImageFont.truetype(str(ENDING_FONT), size)) > W * 0.86:
            size -= 2
        return ImageFont.truetype(str(ENDING_FONT), size)
    question, follow = ending
    y = H * (0.17 if tall else 0.04)                 # clear of the apps' own buttons
    if question:
        f = fitted(question, max(12, round(W * (0.12 if tall else 0.055))))
        d.text((W / 2, y), question, font=f, fill="white", anchor="ma", stroke_width=max(2, f.size // 16),
               stroke_fill="black")
        y += f.size * 1.3
    if follow:
        f = fitted(follow, max(12, round(W * (0.07 if tall else 0.032))))
        half = d.textlength(follow, font=f) / 2 + f.size * 0.5
        d.rectangle((W / 2 - half, y, W / 2 + half, y + f.size * 1.35), fill=(229, 38, 31, 255))
        d.text((W / 2, y + f.size * 0.675), follow, font=f, fill="white", anchor="mm")
    img.save(out)
    return out


def ending_filter(stream: str, dur: float) -> str:
    """Fades the picture in input `stream` over [e0] for the last 3 seconds (less on a very short video)."""
    at = max(0.0, dur - min(3.0, dur / 3))
    return (f"[{stream}:v]format=rgba,fade=in:st={at:.2f}:d=0.25:alpha=1[end];"
            f"[e0][end]overlay=0:0:enable='gte(t,{at:.2f})':eof_action=pass")


def add_ending(src: Path, dur: float, ending: tuple[str, str], cfg_r, out: Path, work: Path) -> Path:
    """The same video, same shape, with the ending drawn over its last seconds."""
    png = work / f"{out.stem}.png"
    try:
        # measured on a real frame: phones store upright video sideways with a "turn me" note
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-frames:v", "1", str(png)], check=True)
        with Image.open(png) as im:
            W, H = im.size
        draw_ending(ending, W, H, png)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-loop", "1", "-i", str(png), "-filter_complex",
                        f"[0:v]null[e0];{ending_filter('1', dur)},scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p[vo]",
                        "-map", "[vo]", "-map", "0:a:0?", "-t", f"{dur:.3f}",
                        *video_encoder_args(cfg_r.get("encoder", "auto"), cfg_r["crf"], cfg_r["preset"],
                                            cfg_r.get("videotoolbox_bitrate", "10M")),
                        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)], check=True)
    finally:
        png.unlink(missing_ok=True)
    return out


def render_clip(src: Path, start: float, end: float, words: list, hook: str, layout: str, cfg_r,
                out: Path, preview: Path, work: Path, ending: tuple[str, str] | None = None) -> Path:
    W, H = cfg_r["width"], cfg_r["height"]
    dur = end - start
    rel = [{"w": w["w"], "s": round(w["s"] - start, 2), "e": round(w["e"] - start, 2)} for w in words]
    graph, cap_y, hook_y = layout_filter(layout, W, H)
    caps = build_caption_track(rel, dur, hook, cfg_r, W, H, cap_y, hook_y, work, out.stem)
    graph += ";[1:v]format=rgba[cap];[v][cap]overlay=0:0:eof_action=pass:format=auto"
    png = work / f"{out.stem}.end.png"
    extra = ["-loop", "1", "-i", str(draw_ending(ending, W, H, png).resolve())] if ending else []
    graph += (f"[e0];{ending_filter('2', dur)}" if ending else "") + ",format=yuv420p[vo]"
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(src.resolve()),
           "-f", "concat", "-safe", "0", "-i", str(caps.resolve()), *extra,
           "-filter_complex", graph, "-map", "[vo]", "-map", "0:a:0?", "-t", f"{dur:.2f}",
           "-af", "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000",
           *video_encoder_args(cfg_r.get("encoder", "auto"), cfg_r["crf"], cfg_r["preset"],
                               cfg_r.get("videotoolbox_bitrate", "10M")),
           "-r", "30", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out.resolve())]
    subprocess.run(cmd, check=True)
    png.unlink(missing_ok=True)
    # Discord-friendly preview (bots without Nitro-boosted servers: 10 MB upload limit)
    budget_kbps = int(9_000_000 * 8 / max(dur, 1) / 1000) - 110
    for kbps in (min(1800, budget_kbps), int(budget_kbps * 0.7), int(budget_kbps * 0.5)):
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(out), "-vf", "scale=540:960",
                        *small_encoder_args(f"{max(kbps, 250)}k"), "-c:a", "aac", "-b:a", "96k",
                        "-movflags", "+faststart", str(preview)], check=True)
        if preview.stat().st_size < 9_500_000:
            break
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
