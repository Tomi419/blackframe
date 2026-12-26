"""AI videos, from an idea to a finished draft.

A project is a list of scenes. Each scene has the line said over it, a description of the picture, and a clip or
still that Higgsfield makes (or that you add yourself). Building joins the scenes into one vertical video with a
voice and word-by-word captions, and saves it as a draft labelled as made with AI.
Projects are plain JSON files in data/studio, so nothing is lost if Blackframe restarts half-way.
"""
from __future__ import annotations

import json
import logging
import platform
import re
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import higgsfield
from .analyze import ASK_RULES, ask_claude, brand_ctx, load_audio, own_captions, transcribe
from .higgsfield import Higgsfield, HiggsfieldError
from .jobs import download, free_name
from .posts import PLATFORMS, describe_media, split_tags
from .render import ENDING, clean, clean_ending, layout_filter, render_clip, video_encoder_args

log = logging.getLogger("studio")
MAX_SCENES = 20
WAIT_S = 45 * 60          # some models take many minutes
TEXT = {"title": 95, "idea": 2000, "look": 400, "headline": 80, "caption": 2000, "yt_title": 95,
        "end_question": 60, "end_follow": 60}

IDEAS_PROMPT = """You plan short vertical AI-generated videos for {brand}, for TikTok, Instagram Reels, YouTube Shorts and X.
{about}
{hint}
Suggest 6 different video ideas that suit AI-generated pictures and need no filming, no real people and no famous
characters. Each must have a clear reason to keep watching: a question answered, a surprise, a story with an ending.
Never present invented events as real news. Reply with JSON only:
{{"ideas": ["one or two plain sentences saying what happens and why someone would watch to the end"]}}"""

PLAN_PROMPT = """You write and direct short vertical AI-generated videos for {brand}, for TikTok, Instagram Reels, YouTube Shorts
and X.
{about}

The owner's idea: {idea}
The look they want: {look}
Length: about {seconds} seconds, in exactly {n} scenes. {mix}

The script ("say") is read by a voice over the pictures. Across all scenes it must come to about {words} words, and no
scene more than {per_scene}. The first line must make someone stop scrolling, every line must follow from the one
before, and the last must pay it off. Plain spoken English, no greetings, no "in this video", no asking for likes or
follows. State only facts you are sure of. Never present invented events as real news.

The picture descriptions ("see") go one at a time to an AI video model that knows nothing about the other scenes, so
each must make sense alone, in 30 to 70 words: the subject, one simple action, the place, the camera, the light. Say the
look in full in every one, and describe anything that comes back (a character, a place) in the same words each time.
No on-screen text, logos, real people, celebrities, or characters from films, games or shows.

The post's caption: {ask}
YouTube says "Subscribe" where the others say "Follow". X ranks down posts that fish for replies, so its version keeps
the hook and the reason to follow and leaves the question out.

Reply with JSON only:
{{"title": "a short name for this project",
  "look": "the look in one sentence",
  "scenes": [{{"say": "", "see": "", "kind": "video or image"}}],
  "headline": "a headline shown on the video for the first few seconds, at most 7 words",
  "caption": "one or two short lines for the post, then the last line, under 260 characters, no hashtags",
  "youtube": "the same caption for YouTube",
  "x": "the caption for X, under 200 characters, no hashtags",
  "end_question": "the caption's question in at most 6 words, shown on the video's last seconds",
  "end_follow": "the reason to follow in at most 6 words, such as Follow for the next fight",
  "hashtags": ["3 to 5 specific tags, most important first, no #fyp or #viral"],
  "yt_title": "a YouTube title, under 70 characters, no hashtags"}}"""
MIX = {"video": 'Every scene is a "video".',
       "image": 'Every scene is an "image": a still that the app slowly zooms, so describe a still picture.',
       "mix": 'Make the first scene, the last scene and any scene that needs movement a "video". Make the rest an '
              '"image": a still that the app slowly zooms, so describe a still picture there.'}

# The joke voices macOS lists beside the real ones
NOVELTY = {"Albert", "Bad News", "Bahh", "Bells", "Boing", "Bubbles", "Cellos", "Fred", "Good News", "Jester", "Junior",
           "Kathy", "Organ", "Ralph", "Superstar", "Trinoids", "Whisper", "Wobble", "Zarvox"}


# ───────────────────────── voice ─────────────────────────
def parse_voices(text: str) -> list[str]:
    """English voices from `say -v ?`, the natural-sounding downloads first."""
    names = []
    for line in text.splitlines():
        m = re.match(r"(.+?)\s+([a-z]{2,3})[_-]\w+\s+#", line)
        if m and m.group(2) == "en" and m.group(1) not in NOVELTY and m.group(1) not in names:
            names.append(m.group(1))
    return sorted(names, key=lambda n: (0 if "Premium" in n else 1 if "Enhanced" in n else 2 if n == "Samantha" else 3, n))


def voices() -> list[str]:
    if platform.system() != "Darwin":
        return []
    return parse_voices(subprocess.run(["say", "-v", "?"], capture_output=True, text=True).stdout)


def speak(text: str, voice: str, out: Path):
    """Read a line aloud with one of the Mac's own voices (free)."""
    if platform.system() != "Darwin":
        raise ValueError("the built-in voices only work on a Mac")
    script = out.with_suffix(".txt")
    script.write_text(text.replace("[[", "").replace("]]", ""))        # [[…]] holds commands for the voice
    raw = out.with_suffix(".aiff")
    r = subprocess.run(["say", "-v", voice, "-o", str(raw), "-f", str(script)], capture_output=True, text=True)
    if r.returncode or not raw.exists():
        raise ValueError(f"the voice {voice} didn't work: {r.stderr.strip()[:200] or 'pick another one'}")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(raw), "-ar", "48000", "-ac", "2", str(out)], check=True)


def time_words(text: str, dur: float, heard: list[dict]) -> list[dict]:
    """When each word of a line is said. The speech-to-text's times are used when it heard the same number of
    words, otherwise they are spread out by length. The words themselves always come from the script."""
    words = text.split()
    if len(heard) == len(words):
        return [{"w": w, "s": h["s"], "e": h["e"]} for w, h in zip(words, heard)]
    start, end = (heard[0]["s"], heard[-1]["e"]) if heard else (0.05, max(0.1, dur - 0.1))
    weights = [len(w) + 2 + (3 if w[-1] in ".!?," else 0) for w in words]
    out, t = [], start
    for w, k in zip(words, weights):
        step = (end - start) * k / sum(weights)
        out.append({"w": w, "s": round(t, 2), "e": round(t + step, 2)})
        t += step
    return out


# ───────────────────────── pictures ─────────────────────────
def length(path: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def has_sound(path: Path) -> bool:
    return bool(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                                "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout.strip())


def scene_length(kind: str, clip: float, voice: float, seconds: float) -> float:
    """How long a scene lasts. The voice decides. Without one, a clip plays in full and a still lasts `seconds`."""
    if not voice:
        return clip if kind == "video" else seconds
    return max(voice + 0.3, min(clip, voice + 1.0)) if kind == "video" else voice + 0.35


def render_scene(media: dict, dur: float, voice: Path | None, own_sound: bool, cfg_r: dict, out: Path, i: int = 0):
    """One scene as a 9:16 segment. Every segment has the same format, so they join without gaps."""
    W, H = cfg_r["width"], cfg_r["height"]
    if media["kind"] == "image":
        n = max(1, round(dur * 30))
        zoom = f"1+0.12*on/{n}" if i % 2 == 0 else f"1.12-0.12*on/{n}"
        src = ["-loop", "1", "-framerate", "30", "-t", f"{dur:.3f}"]
        # drawn at twice the size first, so the slow zoom doesn't shake
        graph = (f"[0:v]scale={W * 2}:{H * 2}:force_original_aspect_ratio=increase,crop={W * 2}:{H * 2},setsar=1,"
                 f"zoompan=z='{zoom}':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=1:s={W}x{H}:fps=30[v]")
        slow, sound = 1.0, False
    else:
        src = []
        clip = media["duration"]
        slow = min(1.3, max(1.0, dur / clip))               # a slightly short clip is slowed, then its last frame held
        graph = layout_filter("fill" if media["width"] / media["height"] < 0.7 else "fit", W, H)[0]
        sound = own_sound and has_sound(Path(media["file"]))
    graph += f";[v]setpts=PTS*{slow:.4f},fps=30,tpad=stop_mode=clone:stop_duration={dur:.3f},format=yuv420p[vo]"
    tracks, inputs = [], []
    if sound:
        graph += f";[0:a:0]atempo={1 / slow:.4f},volume={0.2 if voice else 1.0},aresample=48000[own]"
        tracks.append("[own]")
    if voice:
        inputs = ["-i", str(voice)]
        graph += ";[1:a:0]adelay=120:all=1,aresample=48000[say]"
        tracks.append("[say]")
    graph += ";anullsrc=r=48000:cl=stereo[quiet];" + "".join(tracks) + "[quiet]" + \
             f"amix=inputs={len(tracks) + 1}:normalize=0:duration=longest,aformat=channel_layouts=stereo[ao]"
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", *src, "-i", media["file"], *inputs, "-filter_complex", graph,
                        "-map", "[vo]", "-map", "[ao]", "-t", f"{dur:.3f}",
                        *video_encoder_args(cfg_r.get("encoder", "auto"), 16, "veryfast", "16M"),
                        "-r", "30", "-video_track_timescale", "30000", "-c:a", "aac", "-b:a", "192k", str(out)],
                       capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"scene {i + 1} couldn't be rendered: {r.stderr.strip()[-200:]}")


# ───────────────────────── projects ─────────────────────────
class Studio:
    def __init__(self, app):
        self.app, self.hf = app, Higgsfield()
        self.dir = app.cfg.data_dir / "studio"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()

    # ── storage ──
    def _path(self, pid: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{12}", str(pid)):
            raise KeyError(pid)
        return self.dir / f"{pid}.json"

    def load(self, pid: str) -> dict:
        p = self._path(pid)
        if not p.exists():
            raise KeyError(pid)
        return json.loads(p.read_text())

    def _write(self, proj: dict) -> dict:
        proj["updated"] = time.time()
        p = self._path(proj["id"])
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(proj, indent=1))
        tmp.replace(p)
        return proj

    def list(self) -> list[dict]:
        out = []
        for f in self.dir.glob("*.json"):
            try:
                out.append(json.loads(f.read_text()))
            except ValueError:
                log.warning("unreadable project %s", f.name)
        return sorted(out, key=lambda p: -p["updated"])

    def delete(self, pid: str):
        self.load(pid)
        self._path(pid).unlink()

    # ── models ──
    def model(self, mid: str) -> dict:
        models = self.app.cfg["studio"]["video_models"]
        return next((m for m in models if m["id"] == mid), models[0])

    def models(self) -> list[dict]:
        """The video models on offer, leaving out any this account can't use."""
        listed = (self.hf._status or {}).get("models")
        return [{k: m.get(k) for k in ("id", "name", "about")} for m in self.app.cfg["studio"]["video_models"]
                if not listed or f'"{m["id"]}"' in listed]

    @staticmethod
    def fit_seconds(model: dict, seconds: float) -> int:
        """The nearest length this model can make that isn't shorter than asked, or its longest."""
        if model.get("lengths"):
            return next((n for n in sorted(model["lengths"]) if n >= seconds), max(model["lengths"]))
        lo, hi = model["seconds"]
        return int(min(hi, max(lo, -(-seconds // 1))))

    # ── making and editing a project ──
    def _scene(self, **k) -> dict:
        return {"id": uuid.uuid4().hex[:8], "say": "", "see": "", "kind": "video", "seconds": 5, "media": "",
                "hf_job": "", "error": "", **k}

    def _new(self, **k) -> dict:
        last = next(iter(self.list()), {})                   # start from the choices made last time
        have = voices()
        voice = last.get("voice") if "voice" in last else (have[0] if have else "")
        return {"id": uuid.uuid4().hex[:12], "created": time.time(), "title": "", "idea": "", "look": "", "headline": "",
                "caption": "", "captions": {}, "end_question": ENDING[0], "end_follow": ENDING[1], "hashtags": [], "yt_title": "", "voice": voice, "subs": last.get("subs", True),
                "own_sound": last.get("own_sound", True), "model": last.get("model") or self.model("")["id"],
                "scenes": [], "post": None, **k}

    def ideas(self, hint: str = "") -> list[str]:
        d = ask_claude(self.app.cfg, IDEAS_PROMPT.format(
            **brand_ctx(self.app.cfg), hint=f"The owner is thinking about: {hint.strip()[:500]}" if hint.strip() else ""))
        ideas = [str(i)[:400] for i in d.get("ideas") or [] if str(i).strip()][:6]
        if not ideas:
            raise RuntimeError("Claude's reply couldn't be read. Try again.")
        return ideas

    def plan(self, idea: str, look: str = "", seconds: int = 30, mix: str = "mix") -> dict:
        """Idea → script, picture descriptions and post text (one Haiku call, a fraction of a cent)."""
        if not idea.strip():
            raise ValueError("write a few words about the video first")
        seconds = max(10, min(90, int(seconds)))
        n = max(3, round(seconds / 5))
        d = ask_claude(self.app.cfg, PLAN_PROMPT.format(
            **brand_ctx(self.app.cfg), ask=ASK_RULES, idea=idea.strip()[:TEXT["idea"]], look=look.strip()[:400] or "your choice, to suit the idea",
            seconds=seconds, n=n, words=round(seconds * 2.3), per_scene=13, mix=MIX.get(mix, MIX["mix"])), 6000)
        scenes = [self._scene(say=clean(str(s.get("say") or "")).strip()[:400], see=str(s.get("see") or "").strip()[:2000],
                              kind=mix if mix in ("video", "image") else "image" if s.get("kind") == "image" else "video")
                  for s in (d.get("scenes") or [])[:MAX_SCENES] if isinstance(s, dict)]
        if not scenes:
            raise RuntimeError("Claude's reply couldn't be read. Try again.")
        proj = self._new(idea=idea.strip()[:TEXT["idea"]], scenes=scenes, hashtags=split_tags(
            [str(t) for t in d.get("hashtags") or []])[:6],
            **{k: clean(str(d.get(k) or "")).strip()[:TEXT[k]] for k in ("title", "look", "headline", "caption", "yt_title")})
        proj["title"] = proj["title"] or idea.strip()[:60]
        for k in ("end_question", "end_follow"):
            if text := clean(str(d.get(k) or "")).strip()[:TEXT[k]]:
                proj[k] = text
        proj["captions"] = {p: clean(t) for p, t in own_captions(d, proj["hashtags"]).items()}
        with self.lock:
            return self._write(proj)

    def from_clips(self, files: list[Path]) -> dict:
        """A project from clips you already have, in this order."""
        if not files:
            raise ValueError("pick at least one clip or picture")
        media = [describe_media(f) for f in files[:MAX_SCENES]]
        scenes = [self._scene(kind=m["kind"], media=m["file"]) for m in media]
        with self.lock:
            return self._write(self._new(title=Path(media[0]["file"]).stem.replace("_", " ")[:60], scenes=scenes))

    def save(self, body: dict) -> dict:
        """Apply the page's edits. What Higgsfield made (media, job, error) is only ever changed by the app, so a
        page that was open while a clip arrived can't wipe it out."""
        with self.lock:
            proj = self.load(body.get("id"))
            for k, n in TEXT.items():
                if k in body:
                    proj[k] = str(body[k]).strip()[:n]
            for k in ("subs", "own_sound"):
                if k in body:
                    proj[k] = bool(body[k])
            if "voice" in body:
                proj["voice"] = str(body["voice"])[:80]
            if "model" in body:
                proj["model"] = self.model(str(body["model"]))["id"]
            if "hashtags" in body:
                proj["hashtags"] = split_tags(body["hashtags"])[:15]
            if "scenes" in body:
                old = {s["id"]: s for s in proj["scenes"]}
                proj["scenes"] = []
                for s in body["scenes"][:MAX_SCENES]:
                    mine = old.pop(str(s.get("id")), None) or self._scene()
                    mine.update(say=str(s.get("say") or "").strip()[:400], see=str(s.get("see") or "").strip()[:2000],
                                kind="image" if s.get("kind") == "image" else "video",
                                seconds=max(2, min(30, int(float(s.get("seconds") or 5)))))
                    proj["scenes"].append(mine)
            return self._write(proj)

    def set_media(self, pid: str, sid: str, file: Path) -> dict:
        m = describe_media(file)
        self._update(pid, sid, media=m["file"], kind=m["kind"], error="", hf_job="")
        return self.load(pid)

    def _update(self, pid: str, sid: str, **fields):
        with self.lock:
            try:
                proj = self.load(pid)
            except KeyError:
                return                                       # deleted meanwhile: the clip is still in the library
            for s in proj["scenes"]:
                if s["id"] == sid:
                    s.update(fields)
            self._write(proj)

    # ── making scenes with Higgsfield ──
    @staticmethod
    def missing(s: dict) -> bool:
        """Does this scene still need something made? A still in a video scene is waiting to be brought to life."""
        f = Path(s["media"]) if s["media"] else None
        return not f or not f.is_file() or (s["kind"] == "video" and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"))

    def _recipe(self, proj: dict, s: dict) -> tuple[dict, int | None, str]:
        """(model, seconds, first frame) for one scene."""
        if s["kind"] == "image":
            return self.app.cfg["studio"]["image_model"], None, ""
        model = self.model(proj["model"])
        words = len(s["say"].split())
        want = max(3, words / 2.3 + 0.3) if words and proj["voice"] else s["seconds"]
        f = Path(s["media"]) if s["media"] else None
        still = str(f) if f and f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp") else ""
        return model, self.fit_seconds(model, want), still

    def _todo(self, proj: dict, ids: list[str] | None) -> list[dict]:
        todo = [s for s in proj["scenes"] if (s["id"] in ids if ids else self.missing(s) or s["hf_job"])]
        for i, s in enumerate(proj["scenes"], 1):
            if s in todo and not s["hf_job"] and not s["see"].strip():
                raise ValueError(f"scene {i} needs a description of what we see")
        return todo

    def quote(self, pid: str, ids: list[str] | None = None) -> dict:
        """Credits needed for these scenes (or every missing one). Scenes already being made cost nothing more."""
        proj = self.load(pid)
        todo = self._todo(proj, ids)
        new = [s for s in todo if not s["hf_job"]]
        return {"credits": round(sum(self.hf.quote(*self._recipe(proj, s)) for s in new), 2), "new": len(new),
                "waiting": len(todo) - len(new), "balance": self.hf.status()["credits"]}

    def make(self, job, pid: str, ids: list[str] | None, approved: float) -> dict:
        """Make scenes. Never spends more than the credits approved on screen."""
        q = self.quote(pid, ids)
        if q["credits"] > approved + 0.01:
            raise ValueError(f"the price is now {q['credits']:g} credits, not {approved:g}. Nothing was made: check and "
                             "press the button again")
        if q["balance"] is not None and q["credits"] > q["balance"]:
            raise ValueError(f"this needs {q['credits']:g} credits and you have {q['balance']:g}. Nothing was made")
        proj = self.load(pid)
        todo = self._todo(proj, ids)
        if not todo:
            raise ValueError("every scene already has its clip")
        number = {s["id"]: i for i, s in enumerate(proj["scenes"], 1)}
        # settle each scene's recipe now, so an edit made meanwhile can't change what was approved
        work = [(s, number[s["id"]], self._recipe(proj, s)) for s in todo]
        with ThreadPoolExecutor(2) as pool:
            done = list(pool.map(lambda w: self._make_one(job, proj, *w), work))
        job.say(f"{sum(done)} of {len(done)} scenes ready")
        if not any(done):
            raise RuntimeError("no scene could be made: see the reasons on the scenes")
        return {"project": pid, "made": sum(done)}

    def _make_one(self, job, proj: dict, s: dict, n: int, recipe: tuple) -> bool:
        pid, sid = proj["id"], s["id"]
        try:
            jid = s["hf_job"]
            if jid:
                job.say(f"scene {n}: picking up where it left off")
            else:
                model, seconds, still = recipe
                job.say(f"scene {n}: sent to {model['name']}" + (f", {seconds} seconds" if seconds else ""))
                jid = self.hf.create(model, s["see"], seconds, still)
                self._update(pid, sid, hf_job=jid, error="")
            state, detail = self._wait(jid)
            if state == "failed":
                self._update(pid, sid, hf_job="", error=detail)
                job.say(f"scene {n}: {detail}")
                return False
            got = download(detail, self.app.cfg.library, lambda t: None)
            final = free_name(self.app.cfg.library, f"{proj['title'][:40]} scene {n}{got.suffix}")
            got.replace(final)
            info = describe_media(final)
            self._update(pid, sid, media=str(final), kind=info["kind"], hf_job="", error="")
            job.say(f"scene {n}: ready ({final.name})")
            return True
        except Exception as e:                               # one scene failing must not lose the others
            log.warning("scene %s of %s: %s", n, pid, e)
            self._update(pid, sid, error=str(e)[:300])
            job.say(f"scene {n}: {e}")
            return False

    def _wait(self, jid: str, every: float = 6) -> tuple[str, str]:
        t0, misses = time.time(), 0
        while time.time() - t0 < WAIT_S:
            try:
                state, detail = self.hf.result(jid)
                misses = 0
                if state != "working":
                    return state, detail
            except (HiggsfieldError, subprocess.TimeoutExpired):
                misses += 1
                if misses >= 5:
                    raise
            time.sleep(every)
        raise HiggsfieldError("still not finished after 45 minutes. Press Check again later: it won't cost more")

    # ── building the video ──
    def build(self, job, pid: str) -> dict:
        """Join the scenes into one 9:16 video with voice and captions, and save it as a draft."""
        app, cfg = self.app, self.app.cfg
        proj = self.load(pid)
        scenes = proj["scenes"]
        if not scenes:
            raise ValueError("add a scene first")
        for i, s in enumerate(scenes, 1):
            if not s["media"] or not Path(s["media"]).is_file():
                raise ValueError(f"scene {i} has no clip or picture yet")
        work = cfg.data_dir / "work" / f"studio-{pid}-{job.id}"
        work.mkdir(parents=True, exist_ok=True)
        try:
            parts, words, t = [], [], 0.0
            for i, s in enumerate(scenes):
                job.say(f"scene {i + 1} of {len(scenes)}")
                media, voice, said = describe_media(Path(s["media"])), None, 0.0
                if proj["voice"] and s["say"].strip():
                    voice = work / f"say{i}.wav"
                    speak(s["say"], proj["voice"], voice)
                    said = length(voice)
                dur = scene_length(media["kind"], media["duration"], said, s["seconds"])
                if voice and proj["subs"]:
                    heard = self._hear(voice)
                    words += [{"w": w["w"], "s": t + 0.12 + w["s"], "e": t + 0.12 + w["e"]}
                              for w in time_words(s["say"], said, heard)]
                part = work / f"part{i:02d}.mp4"
                render_scene(media, dur, voice, proj["own_sound"], cfg["render"], part, i)
                parts.append(part)
                t += length(part)
            job.say("joining the scenes and adding captions" if words else "joining the scenes")
            lst = work / "parts.txt"
            lst.write_text("".join(f"file '{p.name}'\n" for p in parts))
            joined = work / "joined.mp4"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy",
                            str(joined)], check=True)
            # projects from before the ending get the standard one; two empty boxes mean no ending
            ending = clean_ending(proj.get("end_question", ENDING[0]), proj.get("end_follow", ENDING[1]))
            name = f"ai_{time.strftime('%Y%m%d-%H%M%S')}_{job.id}{'_end' if ending else ''}"
            out, prev = cfg.data_dir / "clips" / f"{name}.mp4", cfg.data_dir / "previews" / f"{name}_preview.mp4"
            render_clip(joined, 0.0, length(joined), words, proj["headline"], "fill", cfg["render"], out, prev, work,
                        ending)
        finally:
            for f in sorted(work.rglob("*"), reverse=True):
                f.unlink() if f.is_file() else f.rmdir()
            work.rmdir()
        cid = self._draft(proj, out, prev)
        self._mark_built(pid, cid)
        job.say(f"done: draft #{cid} is ready to check")
        return {"clip": cid, "project": pid}

    def _hear(self, voice: Path) -> list[dict]:
        try:
            return transcribe(load_audio(voice), 0.0, self.app.cfg["analysis"])
        except Exception as e:                               # captions still work, just timed less exactly
            log.info("couldn't time the voice: %s", e)
            return []

    def _draft(self, proj: dict, out: Path, prev: Path) -> int:
        media = [describe_media(out)]
        fields = {"media": media, "file": str(out), "preview": str(prev), "duration": media[0]["duration"]}
        old = self.app.db.clip(proj["post"]) if proj.get("post") else None
        if old and old["status"] == "pending_review":        # built again: swap the video, keep any edits to the words
            done = self.app.db.q("UPDATE clips SET media=?, file=?, preview=?, duration=? WHERE id=? AND "
                                 "status='pending_review'", (json.dumps(media), str(out), str(prev),
                                                             media[0]["duration"], old["id"]))
            if done.rowcount:
                for k in ("file", "preview"):
                    if old[k] and Path(old[k]).name.startswith("ai_"):
                        Path(old[k]).unlink(missing_ok=True)
                return old["id"]
        return self.app.save_post({**fields, "caption": proj["caption"], "hook": proj["headline"],
                                   "yt_title": proj["yt_title"] or proj["title"], "hashtags": proj["hashtags"],
                                   "platforms": list(PLATFORMS), "options": {"ai": True, "captions": proj.get("captions") or {}},
                                   "status": "pending_review",
                                   "scheduled_at": None, "reason": "", "results": ""})

    def _mark_built(self, pid: str, cid: int):
        with self.lock:
            try:
                proj = self.load(pid)
            except KeyError:
                return
            proj["post"] = cid
            self._write(proj)

    # ── setting Higgsfield up ──
    def install_tool(self, job):
        job.say("downloading Higgsfield's official tool")
        version = higgsfield.install()
        self.hf._status = None
        job.say(f"installed version {version}. Next: sign in")

    def sign_in(self, job):
        """Opens Higgsfield's own sign-in page in the browser. Blackframe never sees the password."""
        exe = self.hf.path()
        if not exe:
            raise ValueError("install Higgsfield's tool first")
        job.say("a sign-in page is opening in your browser")
        try:
            r = subprocess.run([exe, "auth", "login"], capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL,
                               env=higgsfield.clean_env())
        except subprocess.TimeoutExpired:
            raise RuntimeError("the sign-in wasn't finished within 5 minutes. Press Sign in to try again")
        if r.returncode:
            raise RuntimeError((r.stderr or r.stdout).strip()[-300:] or "the sign-in didn't work")
        s = self.hf.status(fresh=True)
        job.say(s["error"] or f"signed in, {s['credits'] or 0:g} credits left")
