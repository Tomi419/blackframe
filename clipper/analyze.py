"""Finds the best moments in a long video of yours.

Per 10-minute piece:
  1. loudness + laughter/cheering (Apple's sound classifier) → excitement curve → top peaks
  2. transcribe a window around each peak (word timings, free, on this Mac)
  3. Claude judges every candidate (transcript + 2 small frames), trims exact in/out points and writes the
     headline, caption and hashtags. Without an API key the strongest peaks are used as they are.
"""
from __future__ import annotations

import base64
import json
import time
import logging
import platform
import re
import subprocess
import threading
from collections import deque
from pathlib import Path

import numpy as np
import requests

from .posts import caption_for
from .sounds import sound_curves

log = logging.getLogger("analyze")
SR = 16000
HOP = 0.5  # seconds per bin


# ───────────────────────── signals ─────────────────────────
def load_audio(path: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(SR),
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0


def loudness_curve(audio: np.ndarray) -> np.ndarray:
    hop = int(SR * HOP)
    n = len(audio) // hop
    if n == 0:
        return np.zeros(0)
    frames = audio[: n * hop].reshape(n, hop)
    rms = np.sqrt((frames ** 2).mean(axis=1) + 1e-10)
    return 20 * np.log10(rms + 1e-9)


def smooth(x: np.ndarray, seconds: float) -> np.ndarray:
    k = max(1, int(seconds / HOP))
    return np.convolve(x, np.ones(k) / k, mode="same") if len(x) else x


class RobustBaseline:
    """Running median/MAD, so a video that is loud throughout doesn't score 'loud' everywhere."""

    def __init__(self, maxlen=20000):
        self.vals = deque(maxlen=maxlen)

    def z(self, x: np.ndarray) -> np.ndarray:
        self.vals.extend(x.tolist())
        v = np.asarray(self.vals)
        med = np.median(v)
        mad = np.median(np.abs(v - med)) * 1.4826 + 1e-6
        return np.clip((x - med) / mad, -3, 8)


def pick_peaks(curve: np.ndarray, k: int, min_sep_s: float, edge_s: float = 8) -> list[int]:
    c = curve.copy()
    sep, edge = int(min_sep_s / HOP), int(edge_s / HOP)
    c[:edge] = -np.inf
    c[len(c) - edge:] = -np.inf
    out = []
    for _ in range(k):
        i = int(np.argmax(c))
        if not np.isfinite(c[i]):
            break
        out.append(i)
        c[max(0, i - sep): i + sep] = -np.inf
    return out


# ───────────────────────── transcription ─────────────────────────
_whisper = None
_wlock = threading.Lock()


def pick_backend(a: dict) -> str:
    b = a.get("whisper_backend", "auto")
    if b != "auto":
        return b
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        try:
            import mlx_whisper  # noqa: F401
            return "mlx"
        except ImportError:
            pass
    return "faster"


def transcribe(audio: np.ndarray, t0: float, a: dict) -> list[dict]:
    """Returns [{'w','s','e'}] with times relative to the segment start (t0 = window start)."""
    if len(audio) < SR:
        return []
    backend = pick_backend(a)
    words = []
    with _wlock:
        if backend == "mlx":
            try:
                import mlx_whisper
            except ImportError:
                log.warning("mlx-whisper not installed: no captions/transcript")
                return []
            res = mlx_whisper.transcribe(audio.astype(np.float32), path_or_hf_repo=a["whisper_model_mlx"],
                                         language="en", word_timestamps=True,
                                         condition_on_previous_text=False, verbose=None)
            for seg in res.get("segments", []):
                for w in seg.get("words", []):
                    words.append({"w": w["word"].strip(), "s": round(t0 + w["start"], 2),
                                  "e": round(t0 + w["end"], 2)})
            return [w for w in words if w["w"]]
        global _whisper
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            log.warning("faster-whisper not installed: no captions/transcript")
            return []
        if _whisper is None:
            dev = a.get("whisper_device", "auto")
            if dev == "auto":
                try:
                    import ctranslate2
                    dev = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
                except Exception:
                    dev = "cpu"
            _whisper = WhisperModel(a["whisper_model"], device=dev,
                                    compute_type="float16" if dev == "cuda" else "int8")
            log.info("whisper %s loaded on %s", a["whisper_model"], dev)
        segs, _ = _whisper.transcribe(audio, language="en", word_timestamps=True, vad_filter=True,
                                      condition_on_previous_text=False)
        for s_ in segs:
            for w in s_.words or []:
                words.append({"w": w.word.strip(), "s": round(t0 + w.start, 2), "e": round(t0 + w.end, 2)})
    return [w for w in words if w["w"]]


def words_to_lines(words, max_gap=0.8, max_words=14):
    lines, cur = [], []
    for w in words:
        if cur and (w["s"] - cur[-1]["e"] > max_gap or len(cur) >= max_words):
            lines.append(cur)
            cur = []
        cur.append(w)
    if cur:
        lines.append(cur)
    return [f"[{l[0]['s']:.1f}-{l[-1]['e']:.1f}] " + " ".join(x["w"] for x in l) for l in lines]


# ───────────────────────── frames for the judge ─────────────────────────
def grab_frame_b64(video: Path, t: float) -> str | None:
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(t, 0):.2f}", "-i", str(video), "-frames:v", "1",
                        "-vf", "scale=448:-2", "-q:v", "6", "-f", "image2", "-c:v", "mjpeg", "-"],
                       capture_output=True)
    return base64.b64encode(r.stdout).decode() if r.returncode == 0 and r.stdout else None


# ───────────────────────── the AI judge ─────────────────────────
JUDGE_PROMPT = """You are the editor of {brand}, which posts short videos to TikTok, Instagram Reels, YouTube Shorts and X.
{about}
The owner uploaded a longer video, "{title}", to be cut into standalone shorts.
What the owner says it is: {notes}

Below are {n} candidate moments from this part of the video, found by loudness and laughter/cheering detection. For
each you get: the window (seconds into this part), signal strength, the transcript with timestamps, and (if
attached) frames from just before and at the peak.

Only moments you'd score {min_score} or more get used, so only pick those. Pick AT MOST {max_clips} that work as a
standalone short for this kind of video: a strong line, a clear tip or answer, a story with a payoff, a funny or
surprising moment, a big reaction. The viewer must get it with ZERO context, and the first 2 seconds must hook.
Skip: dead air, set-up talk, moments that need prior context, and anything with slurs, sexual content, real-world
threats, doxxing, or that would get an account struck.

NAMES: name a person only when the transcript, the title or the owner's description makes clear they are in that
moment. Never guess who someone is from how they look. If you're not sure, describe them instead.

For each pick set exact start/end in seconds (inside its window, {min_len}-{max_len}s long, never mid-word).
Include the BUILD-UP the payoff needs: usually start about {pre_roll}s before the peak. The very first second must
already have someone talking or something happening. End right after the payoff. Then add:
- hook: on-screen headline, max 7 words, plain and specific
- caption: 1-2 short lines, no hashtags. Line 1 says what happens in words people would search for, no false
  claims. Line 2 asks one short, genuine question about this moment, then gives a reason to follow, such as "Follow
  for more like this". Never ask for likes, shares or tags.
- hashtags: 3-5 specific hashtags, most important first. Never generic ones (#fyp #viral #foryou #trending).
- yt_title: YouTube title, at most 70 characters, plain searchable words, no hashtags
- score: 0-100, how well it would do as a short (be harsh; 80+ only for genuinely great moments)
- reason: one sentence

Reply with ONLY JSON: {{"clips":[{{"candidate_id":1,"start":0.0,"end":0.0,"score":0,"hook":"","caption":"",
"hashtags":[],"yt_title":"","reason":""}}],"skipped":[{{"candidate_id":2,"why":"a few words"}}]}}
List every candidate you did not pick under "skipped", with "why" in at most 6 words. Return {{"clips":[],"skipped":[...]}} if nothing is worth posting.
"""


USAGE_FILE: Path | None = None      # set by the app: data/llm_usage.json


# $ per million tokens (input, output). Haiku 5.5's price applies to prompts under 100k tokens, which ours are.
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.0, 10.0), "claude-opus-5-5": (4.0, 20.0)}


def _usage_state() -> dict:
    try:
        return json.loads(USAGE_FILE.read_text()) if USAGE_FILE and USAGE_FILE.exists() else {}
    except Exception:
        return {}


def record_usage(model: str, usage: dict):
    """Running totals per day (data/llm_usage.json): calls, tokens and dollars, overall and per model."""
    if not USAGE_FILE:
        return
    import datetime as _dt
    day = _dt.date.today().isoformat()
    st = _usage_state()
    d = st.setdefault(day, {"calls": 0, "input": 0, "output": 0, "cache_read": 0, "usd": 0.0})
    i, o = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
    pin, pout = PRICES.get(model, (4.0, 20.0))          # unknown model: assume the dearest
    usd = (i * pin + o * pout) / 1e6
    d["calls"] += 1
    d["input"] += i
    d["output"] += o
    d["cache_read"] += int(usage.get("cache_read_input_tokens") or 0)
    d["usd"] = round(d.get("usd", 0.0) + usd, 4)
    m = d.setdefault("models", {}).setdefault(model, {"calls": 0, "input": 0, "output": 0, "usd": 0.0})
    m["calls"] += 1
    m["input"] += i
    m["output"] += o
    m["usd"] = round(m["usd"] + usd, 4)
    for old in sorted(st)[:-30]:                      # keep a month
        st.pop(old, None)
    try:
        USAGE_FILE.write_text(json.dumps(st, indent=1))
    except Exception:
        pass


def spent_today() -> float:
    import datetime as _dt
    return float(_usage_state().get(_dt.date.today().isoformat(), {}).get("usd", 0.0))


def judge_with_claude(api_key, model, ctx, candidates, use_frames, video: Path, version="2023-06-01", _try=1):
    content = [{"type": "text", "text": JUDGE_PROMPT.format(n=len(candidates), **{"brand": "Blackframe", "about": "", "notes": "(nothing given)", "min_score": 70, **ctx})}]
    for c in candidates:
        block = (f"\n=== CANDIDATE {c['id']} | window {c['win_s']:.1f}-{c['win_e']:.1f}s | peak {c['peak']:.1f}s"
                 f" | loudness z={c['audio_z']:.1f} | laughter/cheering {c.get('laugh', 0):.0%} ===\n"
                 f"TRANSCRIPT:\n" + ("\n".join(words_to_lines(c["words"])) or "(no speech)"))
        content.append({"type": "text", "text": block})
        if use_frames:
            for t in (c["peak"] - 6, c["peak"]):      # 2 small frames: enough to see what's happening
                b = grab_frame_b64(video, t)
                if b:
                    content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                                "data": b}})
    r = requests.post("https://api.anthropic.com/v1/messages",
                      headers={"x-api-key": api_key, "anthropic-version": version,
                               "content-type": "application/json"},
                      json={"model": model, "max_tokens": 6000, "messages": [{"role": "user", "content": content}]},
                      timeout=180)
    r.raise_for_status()
    body = r.json()
    record_usage(model, body.get("usage") or {})
    text = "".join(b.get("text", "") for b in body["content"] if b["type"] == "text")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        log.warning("Claude judge: no JSON in reply (stop: %s, %d chars): %s", body.get("stop_reason"),
                    len(text), text[:200])
        return []
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError as e:
        if _try < 2:                      # occasionally a quote inside a caption breaks the JSON: ask again once
            log.warning("Claude judge reply wasn't valid JSON (%s), asking again", e)
            return judge_with_claude(api_key, model, ctx, candidates, use_frames, video, version, _try + 1)
        raise
    clips = data.get("clips", [])
    log.info("Claude judge: %d candidates, picked %s, skipped %s", len(candidates),
             [(c.get("candidate_id"), c.get("score")) for c in clips],
             [(x.get("candidate_id"), str(x.get("why", ""))[:60]) for x in data.get("skipped", [])])
    return clips


# ───────────────────────── main entry ─────────────────────────
class SegmentAnalyzer:
    @property
    def a(self):
        return self.cfg["analysis"]      # read live, so dashboard setting changes apply straight away

    def __init__(self, cfg):
        self.cfg = cfg
        self.notify = None

    @property
    def api_key(self):
        return self.cfg.env("ANTHROPIC_API_KEY")

    def analyze(self, video: Path, ctx: dict) -> list[dict]:
        a = self.a
        audio = load_audio(video)
        loud = loudness_curve(audio)
        n = len(loud)
        if n < 60:
            return []
        za = RobustBaseline().z(smooth(loud, 2.0))
        react, _ = sound_curves(video, n, HOP) if a.get("sound_classifier", True) else (np.zeros(n), np.zeros(n))
        w = a["weights"]
        parts = [(w["audio"], za)]
        if react.max() > 0:
            parts.append((w["laughter"], smooth(react, 2.0) * 6.0))      # 0..1 → ~0..6, like a z-score
        curve = smooth(sum(wt * x for wt, x in parts) / sum(wt for wt, _ in parts), 3.0)
        dur = n * HOP
        candidates = []
        for k, i in enumerate(pick_peaks(curve, a["candidates_per_segment"], a["min_separation_s"]), 1):
            p = i * HOP
            ws, we = max(0.0, p - a["pre_roll_s"] - 8), min(dur, p + max(22, a["max_clip_seconds"] - a["pre_roll_s"]))
            words = transcribe(audio[int(ws * SR): int(we * SR)], ws, a)
            j0, j1 = max(0, i - 6), min(n, i + 6)
            candidates.append({"id": k, "peak": p, "win_s": ws, "win_e": we, "words": words,
                               "audio_z": float(za[j0:j1].max()), "laugh": float(react[j0:j1].max()),
                               "excite": float(curve[i])})
        if not candidates:
            log.info("%s: no candidate moments (flat audio)", video.name)
            return []

        picks = self._judge(candidates, ctx, video)
        if picks is None:                          # over the day's AI budget: no clips from this chunk
            return []

        out = []
        by_id = {c["id"]: c for c in candidates}
        for p in sorted(picks, key=lambda x: -x.get("score", 0))[: a["max_clips_per_segment"]]:
            c = by_id.get(p.get("candidate_id"))
            if not c:
                continue
            s, e = self._clamp(float(p["start"]), float(p["end"]), c, dur)
            out.append({**p, "start": s, "end": e,
                        "words": [x for x in c["words"] if x["s"] >= s - 0.05 and x["e"] <= e + 0.05]})
        return out

    def _judge(self, candidates, ctx, video):
        """Haiku screens every moment; Sonnet re-checks only what passes. None = over today's budget."""
        a = self.a
        picks = []
        llm = a["llm"]
        budget = float(llm.get("daily_budget_usd", 1.0))
        if self.api_key and llm["enabled"]:
            jctx = {**ctx, "max_clips": a["max_clips_per_segment"], "min_len": a["min_clip_seconds"],
                    "max_len": a["max_clip_seconds"], "pre_roll": a["pre_roll_s"],
                    "min_score": llm["min_score"]}
            ver = llm.get("anthropic_version", "2023-06-01")
            try:
                if spent_today() >= budget * float(llm.get("hard_stop_multiple", 2.0)):
                    self._over_budget(budget)
                    return None                    # no AI left today: better no clip than an unjudged one
                # 1) the cheap model screens all of this piece's moments
                picks = judge_with_claude(self.api_key, llm["model"], jctx, candidates, llm["use_frames"],
                                          video, ver)
                # 2) the stronger model re-checks only what passed, and writes those captions
                final = llm.get("final_model") or ""
                margin = int(llm.get("screen_margin", 4))
                passed = [p for p in picks if p.get("score", 0) >= llm["min_score"] - margin]
                by_id0 = {c["id"]: c for c in candidates}
                chosen = [by_id0[p["candidate_id"]] for p in passed if p.get("candidate_id") in by_id0]
                if final and final != llm["model"] and chosen:
                    if spent_today() < budget:
                        picks = judge_with_claude(self.api_key, final, jctx, chosen, llm["use_frames"], video, ver)
                    else:
                        log.info("daily AI budget $%.2f used: keeping %s's picks without the %s re-check",
                                 budget, llm["model"], final)
                low = [p for p in picks if p.get("score", 0) < llm["min_score"]]
                if low:
                    log.info("dropped %d pick(s) under min_score %s: %s", len(low), llm["min_score"],
                             [(p.get("score"), p.get("hook")) for p in low])
                picks = [p for p in picks if p.get("score", 0) >= llm["min_score"]]
            except Exception as e:     # API down or out of credit: skip, don't flood review with unjudged clips
                log.error("Claude judge failed, skipping this chunk: %s", e)
                return []
        if not self.api_key or not llm["enabled"]:
            picks = self._heuristic(candidates, ctx)
        return picks

    def _over_budget(self, budget: float):
        import datetime as _dt
        today = _dt.date.today().isoformat()
        if getattr(self, "_budget_warned", "") != today:
            self._budget_warned = today
            msg = (f"AI spend reached ${spent_today():.2f} today (cap ${budget:.2f} x "
                   f"{self.a['llm'].get('hard_stop_multiple', 2.0)}): no more clips judged until midnight.")
            log.warning(msg)
            if getattr(self, "notify", None):
                try:
                    self.notify(msg)
                except Exception:
                    pass

    def _clamp(self, s, e, c, dur):
        a = self.a
        s, e = max(0.0, min(s, c["peak"] - 2)), min(dur, max(e, c["peak"] + 2))
        if e - s < a["min_clip_seconds"]:
            e = min(dur, s + a["min_clip_seconds"])
        if e - s > a["max_clip_seconds"]:
            s = e - a["max_clip_seconds"]
        # never cut mid-word
        for w in c["words"]:
            if w["s"] < s < w["e"]:
                s = w["s"] - 0.1
            if w["s"] < e < w["e"]:
                e = w["e"] + 0.15
        return round(max(0.0, s), 2), round(min(dur, e), 2)

    def _heuristic(self, candidates, ctx):
        strong = [c for c in candidates if c["excite"] >= 1.5]   # only clearly-above-normal peaks
        top = sorted(strong, key=lambda c: -c["excite"])[: self.a["max_clips_per_segment"]]
        return [{"candidate_id": c["id"], "start": c["peak"] - self.a["pre_roll_s"], "end": c["peak"] + 12,
                 "score": float(min(99, 55 + 8 * c["excite"])), "hook": "", "caption": ctx.get("title", ""),
                 "hashtags": [], "yt_title": ctx.get("title", "")[:95],
                 "reason": "One of the loudest moments (picked without Claude)"} for c in top]


# ───────────────────────── captions for a post ─────────────────────────
# Shared with the AI video tab. Platforms hold back posts that trick people into engaging, so the ask is a real
# question about this post plus an honest reason to follow, once each.
ASK_RULES = """End with a last line, on its own line, that does two things in under 110 characters:
1. One question about this post that takes a few words to answer and that people will disagree on, such as who should
   fight next, who really won, or what happens after the last shot. Never one that could sit under any video.
2. A reason to follow, saying what the account keeps making, such as "Follow for the next fight".
If the notes already hold a question or a follow line, keep the owner's instead of adding another. Never promise a
sequel, a date, or that a commenter's idea will be made unless the notes say so. Never ask for likes, shares or tags,
never ask people to comment a set word or emoji, and never hold something back until people follow."""


CAPTION_PROMPT = """You write social media posts for {brand}, which posts to TikTok, Instagram, YouTube and X.
{about}

What the owner says this post is about: {notes}
What's said in the video: {transcript}
{pictures}

Write the way the owner wrote the notes: plain and specific, no claims beyond the notes, the transcript and what is
clearly visible. Never guess who a person is from how they look.

{ask}
YouTube says "Subscribe" where the others say "Follow". X ranks down posts that fish for replies, so its version keeps
the hook and the reason to follow and leaves the question out.

Reply with JSON only:
{{"caption": "one or two short lines, then the last line, under 260 characters, no hashtags",
  "youtube": "the same caption for YouTube",
  "x": "the caption for X, under 200 characters, no hashtags",
  "end_question": "the caption's question in at most 6 words, shown on the video's last seconds",
  "end_follow": "the reason to follow in at most 6 words, such as Follow for the next fight",
  "hashtags": ["3 to 5 specific tags, most important first, no #fyp or #viral"],
  "title": "a YouTube title, under 70 characters, no hashtags",
  "headline": "a headline to show on the video, at most 7 words"}}"""


def _image_b64(path: Path) -> str:
    import io
    from PIL import Image
    with Image.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((640, 640))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode()


def claude_key(cfg) -> str:
    """The API key, or a readable reason why Claude can't be asked right now."""
    llm, key = cfg["analysis"]["llm"], cfg.env("ANTHROPIC_API_KEY")
    if not key or not llm.get("enabled", True):
        raise ValueError("Claude is switched off or has no API key (Settings)")
    if spent_today() >= float(llm["daily_budget_usd"]) * float(llm.get("hard_stop_multiple", 2.0)):
        raise ValueError("Today's AI budget is used up. It resets at midnight, or raise it in Settings.")
    return key


def ask_claude(cfg, content, max_tokens: int = 2000) -> dict:
    """One Haiku call that answers in JSON, inside the daily AI budget. `content`: the prompt, or message blocks."""
    llm, key = cfg["analysis"]["llm"], claude_key(cfg)
    r = requests.post("https://api.anthropic.com/v1/messages",
                      headers={"x-api-key": key, "anthropic-version": llm.get("anthropic_version", "2023-06-01"),
                               "content-type": "application/json"},
                      json={"model": llm["model"], "max_tokens": max_tokens,
                            "messages": [{"role": "user", "content": content}]}, timeout=120)
    if r.status_code >= 400:
        raise RuntimeError(f"Claude {r.status_code}: {r.text[:200]}")
    body = r.json()
    record_usage(llm["model"], body.get("usage") or {})
    m = re.search(r"\{.*\}", "".join(b.get("text", "") for b in body["content"] if b["type"] == "text"), re.S)
    try:
        d = json.loads(m.group(0)) if m else {}
    except ValueError:
        d = {}
    if not d:
        raise RuntimeError("Claude's reply couldn't be read. Try again.")
    return d


def write_caption(cfg, media: list[dict], notes: str) -> dict:
    """Caption, hashtags, title and headline for a post, from its media and the owner's notes (one Haiku call)."""
    claude_key(cfg)                           # before the slow part, listening to the video
    if not media and not notes.strip():
        raise ValueError("Add media, or a few words about the post, first")
    transcript, shots = "", []
    for m in media[:3]:
        f = Path(m["file"])
        if m["kind"] == "image":
            shots.append(_image_b64(f))
            continue
        shots += [b for b in (grab_frame_b64(f, m["duration"] * k) for k in (0.15, 0.6)) if b]
        try:                                  # the first 3 minutes are plenty for a caption
            transcript += " ".join(w["w"] for w in transcribe(load_audio(f)[: SR * 180], 0.0, cfg["analysis"]))
        except Exception as e:                # silent video, or speech-to-text isn't installed
            log.info("no transcript for %s: %s", f.name, e)
    prompt = CAPTION_PROMPT.format(**brand_ctx(cfg), ask=ASK_RULES, notes=notes.strip()[:1500] or "(nothing given)",
                                   transcript=transcript[:3000] or "(no speech)",
                                   pictures="Pictures from the post are attached." if shots else "")
    content = [{"type": "text", "text": prompt}] + [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b}} for b in shots]
    d = ask_claude(cfg, content)
    if not d.get("caption"):
        raise RuntimeError("Claude's reply couldn't be read. Try again.")
    tags = [str(t) for t in d.get("hashtags") or []][:6]
    return {"caption": str(d["caption"])[:400], "hashtags": tags, "captions": own_captions(d, tags),
            "ending": {k: str(d.get(f"end_{k}") or "").strip()[:60] for k in ("question", "follow")},
            "title": str(d.get("title") or "")[:95], "headline": str(d.get("headline") or "")[:80]}


def own_captions(d: dict, tags: list[str]) -> dict:
    """The YouTube and X captions from Claude's reply. A platform's own caption is posted as it is, so it needs its tags."""
    out = {}
    for plat in ("youtube", "x"):
        if text := str(d.get(plat) or "").strip()[:400]:
            out[plat] = caption_for(plat, {"caption": text, "hashtags": tags})
    return out


def brand_ctx(cfg) -> dict:
    b = cfg.raw.get("brand") or {}
    about = (b.get("about") or "").strip()
    return {"brand": b.get("name") or "Blackframe", "about": f"About it: {about}" if about else ""}
