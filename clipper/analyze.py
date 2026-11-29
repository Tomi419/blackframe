"""Finds the most clippable moments in a 10-minute segment.

Pipeline per segment:
  1. audio loudness curve (screams, hype)          ─┐
  2. chat velocity + hype-keyword curve (shifted)   ├─► excitement curve ─► top-N peaks
  3. z-scored against the whole session so far     ─┘
  4. transcribe a window around each peak (faster-whisper, word timings)
  5. Claude judges every candidate (transcript + chat + 3 frames) → picks the
     bangers, trims exact in/out points, writes hook / caption / hashtags.
     Without an API key a heuristic fallback picks the top peaks.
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


def chat_curves(msgs, seg_start: float, n_bins: int, delay: float, keywords: list[str]):
    rate, kw = np.zeros(n_bins), np.zeros(n_bins)
    kws = [k.lower() for k in keywords]
    for ts, _user, text in msgs:
        i = int((ts - delay - seg_start) / HOP)
        if 0 <= i < n_bins:
            rate[i] += 1
            t = text.lower()
            toks = set(re.findall(r"[\w']+|[^\w\s]", t))
            hits = sum(1 for k in kws if (k in toks if len(k) <= 3 else k in t))
            hits += min(t.count("?") // 4, 2)          # "?????" spam
            hits += 1 if len(text) >= 6 and text.isupper() else 0  # ALL CAPS (checked before lowercasing)
            kw[i] += min(hits, 4)
    return rate, kw


def smooth(x: np.ndarray, seconds: float) -> np.ndarray:
    k = max(1, int(seconds / HOP))
    return np.convolve(x, np.ones(k) / k, mode="same") if len(x) else x


class RobustBaseline:
    """Session-wide median/MAD so a loud streamer doesn't score 'loud' all day."""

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
JUDGE_PROMPT = """You are the head editor of a viral streamer-clips page (TikTok, Instagram Reels, YouTube Shorts).
Streamer: {streamer}. Game: {game}. Stream title: "{title}".
{campaign}

Below are {n} candidate moments from the last 10 minutes of the stream, found by loudness, laughter/scream detection and chat/emoji spikes.
For each you get: the window (seconds into the chunk), signal strength, a sample of chat, the transcript with
timestamps, and (if attached) frames from just before and at the peak.

Only moments you'd score {min_score} or more get posted, so only pick those. Pick AT MOST {max_clips} moments that would genuinely go viral as a standalone short. Great clips: a big
reaction (screaming, rage, laughing fit), a funny line, a chaotic/absurd GTA moment (crash, police chase,
fail, glitch, wild NPC, or the equivalent in whatever they're doing), a story with a punchline, a W/L moment chat erupts over. The viewer must get it
with ZERO context, and the first 2 seconds must hook. Skip: menus/loading, dead air, inside jokes,
moments that need prior context, and ANYTHING with slurs, sexual content, real-world threats, doxxing,
or content that would get a TikTok account struck.

NAMES: name a person only when the transcript, the title or a description above makes clear they are in that
moment (someone says their name, or the description lists who is in the video). Never guess who someone is from
how they look, and don't assume the channel's owner is on screen. If you're not sure who it is, describe them
("the boys", "his friend") instead. Wrong names break campaign rules and mislead viewers.

For each pick set exact start/end in seconds (inside its window, {min_len}-{max_len}s long, never mid-word).
Include the BUILD-UP: by default start {pre_roll}s (35-45s) before the peak so viewers see what led to it;
only start later if those seconds are clearly dead air. The very first second must already have someone
talking or something happening (nudge the start a few seconds to the nearest line if it opens on silence):
viewers swipe in the first 2 seconds. End right after the payoff, ideally on a beat that loops back cleanly. Then add:
- hook: on-screen title, max 7 words, punchy, can use 1 emoji (e.g. "KAI MEETS THE COPS IN GTA 6 😭")
- caption: 1-2 short lines, no hashtags. Line 1 says what happens using the words people search (the
  streamer's name and "GTA 6" when it's GTA 6), curiosity-driven, no false claims. Line 2 is a short, genuine
  question viewers will want to answer in the comments (e.g. "Would you have taken the deal?"). Never ask for
  likes, follows, shares or "comment X": the platforms push engagement bait down.
- hashtags: 3-5 specific hashtags, most important first: the game (#GTA6 for GTA 6), then the streamer, then
  1-2 about the moment. Never generic ones (#fyp #viral #foryou #clips #trending). A person's hashtag only if
  you named them under the rule above.
- yt_title: YouTube Shorts title, ≤ 70 chars, starts with the streamer's name, plain searchable words
  (include "GTA 6" when it's GTA 6), at most 1 emoji, no hashtags
- score: 0-100 predicted virality (be harsh; 80+ only for genuinely great moments)
- reason: one sentence

Reply with ONLY JSON: {{"clips":[{{"candidate_id":1,"start":0.0,"end":0.0,"score":0,"hook":"","caption":"",
"hashtags":[],"yt_title":"","reason":"","campaigns":[]}}],"skipped":[{{"candidate_id":2,"why":"a few words"}}]}}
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


def record_usage(model: str, usage: dict, candidates=()):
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


def log_judged(candidates, picks):
    """One line per judged segment: the strongest signals and the scores Claude gave."""
    if not USAGE_FILE or not candidates:
        return
    row = {"t": round(time.time()), "n": len(candidates),
           "excite": round(max(c.get("excite", 0) for c in candidates), 2),
           "audio_z": round(max(c.get("audio_z", 0) for c in candidates), 2),
           "chat": round(max(c.get("chat_mult", 0) for c in candidates), 2),
           "laugh": round(max(c.get("laugh", 0) for c in candidates), 2),
           "scores": [p.get("score", 0) for p in (picks or [])]}
    try:
        with open(USAGE_FILE.with_name("judge_log.jsonl"), "a") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass


def judge_with_claude(api_key, model, ctx, candidates, use_frames, video: Path, version="2023-06-01", _try=1):
    content = [{"type": "text", "text": JUDGE_PROMPT.format(n=len(candidates), **{"campaign": "", "min_score": 70, **ctx})}]
    for c in candidates:
        block = (f"\n=== CANDIDATE {c['id']} | window {c['win_s']:.1f}-{c['win_e']:.1f}s | peak {c['peak']:.1f}s"
                 f" | loudness z={c['audio_z']:.1f} | chat x{c['chat_mult']:.1f} vs normal"
                 f" | laughter/scream {c.get('laugh', 0):.0%} | gunfire/explosion {c.get('action', 0):.0%} ===\n"
                 f"CHAT: {' | '.join(c['chat_sample'][:20]) or '(no chat data)'}\n"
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
    record_usage(model, body.get("usage") or {}, candidates)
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
             [(x.get("candidate_id"), str(x.get("why", ""))[:60]) for x in data.get("skipped", [])],
             extra={"event": "judged", "model": model, "candidates": len(candidates), "picked": len(clips),
                    "input_tokens": (body.get("usage") or {}).get("input_tokens"),
                    "output_tokens": (body.get("usage") or {}).get("output_tokens")})
    return clips


# ───────────────────────── main entry ─────────────────────────
class SegmentAnalyzer:
    @property
    def a(self):
        return self.cfg["analysis"]      # read live, so dashboard setting changes apply straight away

    def __init__(self, cfg):
        self.cfg = cfg
        self.api_key = cfg.env("ANTHROPIC_API_KEY")
        self.audio_base, self.chat_base, self.kw_base = RobustBaseline(), RobustBaseline(), RobustBaseline()

    def analyze(self, video: Path, seg_start: float, chat_msgs: list, ctx: dict) -> list[dict]:
        a = self.a
        audio = load_audio(video)
        loud = loudness_curve(audio)
        n = len(loud)
        if n < 60:
            return []
        rate, kw = chat_curves(chat_msgs, seg_start, n, a["chat_reaction_delay_s"], a["hype_keywords"])
        have_chat = rate.sum() > 20
        za = self.audio_base.z(smooth(loud, 2.0))
        zc = self.chat_base.z(smooth(rate, 4.0)) if have_chat else np.zeros(n)
        zk = self.kw_base.z(smooth(kw, 4.0)) if have_chat else np.zeros(n)
        react, action = (sound_curves(video, n, HOP) if a.get("sound_classifier", True)
                         else (np.zeros(n), np.zeros(n)))
        have_sounds = react.max() > 0 or action.max() > 0
        # laughter/screams count fully, GTA gunfire/explosions count half; scale 0..1 → ~0..6 like a z-score
        zl = smooth(np.maximum(react, 0.5 * action), 2.0) * 6.0
        w = a["weights"]
        parts = [(w["audio"], za)]
        if have_chat:
            parts += [(w["chat"], zc), (w["keywords"], zk)]
        if have_sounds:
            parts += [(w.get("laughter", 0.3), zl)]
        total = sum(wt for wt, _ in parts)
        curve = smooth(sum(wt * x for wt, x in parts) / total, 3.0)
        peaks = pick_peaks(curve, a["candidates_per_segment"], a["min_separation_s"])
        dur = n * HOP
        chat_mean = rate.mean() + 1e-6
        candidates = []
        for k, i in enumerate(peaks, 1):
            p = i * HOP
            ws, we = max(0.0, p - a.get("pre_roll_s", 40) - 8), min(dur, p + 22)
            words = transcribe(audio[int(ws * SR): int(we * SR)], ws, a)
            lo, hi = seg_start + ws + a["chat_reaction_delay_s"], seg_start + we + a["chat_reaction_delay_s"]
            sample = [t for ts, _u, t in chat_msgs if lo <= ts <= hi][:60]
            j0, j1 = max(0, i - 6), min(n, i + 6)
            candidates.append({"id": k, "peak": p, "win_s": ws, "win_e": we, "words": words,
                               "audio_z": float(za[j0:j1].max()),
                               "chat_mult": float(rate[j0:j1].mean() / chat_mean) if have_chat else 0.0,
                               "laugh": float(react[j0:j1].max()), "action": float(action[j0:j1].max()),
                               "excite": float(curve[i]), "chat_sample": sample})
        if not candidates:
            log.info("%s: no candidate moments (flat audio%s)", video.name, ", no chat" if not have_chat else "")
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
                    "max_len": a["max_clip_seconds"], "pre_roll": a.get("pre_roll_s", 40),
                    "min_score": llm["min_score"]}
            ver = llm.get("anthropic_version", "2023-06-01")
            try:
                if spent_today() >= budget * float(llm.get("hard_stop_multiple", 2.0)):
                    self._over_budget(budget)
                    return None                    # no AI left today: better no clip than an unjudged one
                # 1) the cheap model screens all of this chunk's moments
                picks = judge_with_claude(self.api_key, llm["model"], jctx, candidates, llm["use_frames"],
                                          video, ver)
                log_judged(candidates, picks)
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
        name = ctx["streamer"].upper()
        gta = "GTA" in ctx.get("game", "GTA 6")
        pre = self.a.get("pre_roll_s", 40)
        return [{"candidate_id": c["id"], "start": c["peak"] - pre, "end": c["peak"] + 12,
                 "score": float(min(99, 55 + 8 * c["excite"])),
                 "hook": f"{name} LOST IT{' IN GTA 6' if gta else ''} 😭",
                 "caption": f"{ctx['streamer']}{' in GTA 6' if gta else ''} is a different breed 💀",
                 "hashtags": [], "yt_title": f"{ctx['streamer']}{' GTA 6' if gta else ''} moment 😭",
                 "reason": f"loudness z={c['audio_z']:.1f}, chat x{c['chat_mult']:.1f}, "
                           f"laughter {c.get('laugh', 0):.0%}"} for c in top]
