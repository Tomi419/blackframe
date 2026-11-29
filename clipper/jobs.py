"""Background jobs the dashboard (and CLI) can start: analyse a VOD/file, post your own video, test post,
health check, self-test."""
from __future__ import annotations

import itertools
import json
import logging
import re
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import requests

from .config import ROOT, Streamer
from .money import campaign_ctx

# YouTube makes downloaders solve a JavaScript challenge: Deno runs it, and this lets yt-dlp fetch the
# solver script it needs (it is also installed with the yt-dlp-ejs package).
YTDLP_EXTRA = ["--remote-components", "ejs:github"]

log = logging.getLogger("jobs")


class Job:
    _ids = itertools.count(1)

    def __init__(self, kind: str, title: str):
        self.id, self.kind, self.title = next(self._ids), kind, title
        self.status, self.lines, self.result = "running", [], None
        self.started, self.ended = time.time(), 0.0

    def say(self, text: str):
        log.info("[job %d] %s", self.id, text)
        self.lines.append(f"{time.strftime('%H:%M:%S')}  {text}")

    def view(self) -> dict:
        return {"id": self.id, "kind": self.kind, "title": self.title, "status": self.status,
                "lines": self.lines[-200:], "result": self.result, "started": self.started, "ended": self.ended}


class JobManager:
    def __init__(self, app):
        self.app, self.jobs = app, {}
        self.lock = threading.Lock()

    def start(self, kind: str, title: str, fn, *args) -> Job:
        with self.lock:
            busy = [j for j in self.jobs.values() if j.kind == kind and j.status == "running"]
            if busy:
                return busy[0]
            job = Job(kind, title)
            self.jobs[job.id] = job

        def runner():
            try:
                job.result = fn(job, *args)
                job.status = "done"
            except Exception as e:
                job.say(f"failed: {e}")
                log.debug(traceback.format_exc())
                job.status = "failed"
            finally:
                job.ended = time.time()

        threading.Thread(target=runner, daemon=True, name=f"job-{kind}").start()
        return job

    def list(self) -> list[dict]:
        return [j.view() for j in sorted(self.jobs.values(), key=lambda j: -j.id)][:30]

    # ── job bodies ──
    def analyze_source(self, job: Job, source: str, streamer_name: str, start: str = "", end: str = "",
                       cleanup: bool = False, campaign_id: str = "", source_note: str = ""):
        """Clip a past stream: a local file path or any URL yt-dlp understands (Twitch/Kick/YouTube VOD)."""
        app, cfg = self.app, self.app.cfg
        s = next((x for x in cfg.streamers if x.name == streamer_name), None) or Streamer(name=streamer_name or "VOD")
        work = cfg.data_dir / "jobs" / f"job{job.id}-{time.strftime('%Y%m%d-%H%M%S')}"   # never another job's
        work.mkdir(parents=True, exist_ok=True)
        if source.startswith(("http://", "https://")):
            job.say(f"downloading {source} {('(' + start + ' to ' + end + ')') if start or end else ''}")
            cmd = [sys.executable, "-m", "yt_dlp", *YTDLP_EXTRA, "-q", "--no-part", "-f", "best[height<=720]/best",
                   "-o", str(work / "src.%(ext)s"), source]
            if start or end:
                cmd[3:3] = ["--download-sections", f"*{start or '0'}-{end or 'inf'}"]
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                why = (r.stderr or r.stdout or "").strip().splitlines()
                err = (r.stderr or "").lower()
                tip = (" Fix: brew install deno" if "no supported javascript runtime" in err else
                       " Fix: ./clipperctl update (updates the YouTube downloader)" if "challenge" in err else "")
                raise RuntimeError(f"download failed: {' | '.join(why[-3:])[:400]}{tip}")
            src = next(work.glob("src.*"))
        else:
            src = Path(source).expanduser()
            if not src.exists():
                raise FileNotFoundError(source)
            if start or end:
                job.say(f"cutting {start or 'start'} to {end or 'end'}")
                cut = work / "src.mp4"
                subprocess.run(["ffmpeg", "-y", "-v", "error", *(["-ss", start] if start else []),
                                *(["-to", end] if end else []), "-i", str(src), "-c", "copy", str(cut)], check=True)
                src = cut
        title = Path(source).name
        if source.startswith(("http://", "https://")):
            r = subprocess.run([sys.executable, "-m", "yt_dlp", *YTDLP_EXTRA, "--skip-download", "--print", "title", source],
                               capture_output=True, text=True)
            title = r.stdout.strip() or title
            job.say(f"stream title: {title}")
        seg_len = cfg["recorder"]["segment_seconds"]
        job.say(f"splitting into {seg_len // 60}-minute chunks")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
                        "-c", "copy", "-f", "segment", "-segment_time", str(seg_len), "-reset_timestamps", "1",
                        str(work / "chunk_%03d.ts")], check=True)
        chunks = sorted(work.glob("chunk_*.ts"))
        made = []
        sid = app.db.start_session(s.name, "vod", source[:200], Path(source).name[:200], "VOD")
        for i, ch in enumerate(chunks, 1):
            job.say(f"analysing chunk {i}/{len(chunks)}")
            seg_start = time.time()
            picks = app.analyzer.analyze(ch, seg_start, [], {
                "streamer": s.name, "title": title,
                "game": "whatever game is on screen (a past stream; no live chat data, judge on audio, "
                        "transcript and frames)",
                "campaign": "\n".join(x for x in (source_note, campaign_ctx(
                    ([app.campaigns.get(campaign_id)] if campaign_id and app.campaigns.get(campaign_id) else [])
                    + [c for c in app.campaigns.live_for(s.name) if c["id"] != campaign_id])) if x)})
            for p in picks:
                if campaign_id:          # a watched channel's campaign takes every clip of its videos
                    said = p.get("campaigns") if isinstance(p.get("campaigns"), list) else []
                    p["campaigns"] = [campaign_id] + [x for x in said if x != campaign_id]
                clip = app.make_clip(s, sid, "vod", ch, seg_start, p)
                made.append(clip["id"])
                job.say(f"clip #{clip['id']}: {clip['hook']} (score {clip['score']:.0f})")
        app.db.end_session(sid)
        if cleanup:                     # automatic jobs: drop the download now rather than after 2 days
            for f in work.iterdir():
                f.unlink(missing_ok=True)
        job.say(f"done: {len(made)} clips sent to review")
        return {"clips": made}

    def original(self, job: Job, file: str, headline: str, notes: str = ""):
        """Your own video (news, commentary, a reaction): 9:16 + headline card + captions, then into Review.
        Original posts are what get the accounts through YouTube's and X's originality checks."""
        app, cfg = self.app, self.app.cfg
        return make_original(cfg, app.db, app.n, app.analyzer.a, job.say, Path(file), headline, notes)

    def health(self, job: Job):
        from .health import run_checks
        job.say("checking every key, account and tool")
        res = run_checks(self.app.cfg, send_discord=False)
        bad = [r for r in res if not r["ok"]]
        job.say("all good" if not bad else f"{len(bad)} problem(s): " + ", ".join(r["name"] for r in bad))
        return res

    def selftest(self, job: Job, include_live: bool = False):
        marker = "" if include_live else "not live"
        job.say(f"running the test suite ({'all layers' if include_live else 'unit + integration + e2e'})")
        cmd = [sys.executable, "-m", "pytest", "tests", "-q", "--no-header", "-p", "no:cacheprovider"]
        if marker:
            cmd += ["-m", marker]
        p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in p.stdout:
            if line.strip():
                job.say(line.rstrip())
        rc = p.wait()
        if rc != 0:
            raise RuntimeError(f"tests failed (exit {rc})")
        return {"exit": rc}

    def test_post(self, job: Job, wait_min: int = 15):
        return run_test_post(self.app.cfg, self.app.db, self.app.n, job.say, wait_min)


def run_test_post(cfg, db, n, say, wait_min: int = 15, api=None):
    """Render a test clip → #clips (+ dashboard) → on ✅ post it (TikTok/YouTube private, IG Story) → links."""
    from .poster import Poster
    from .render import render_clip, small_encoder_args

    d = cfg.data_dir
    src, out, prev = d / "work" / "test_src.mp4", d / "clips" / "TEST_post.mp4", d / "previews" / "TEST_post_prev.mp4"
    say("1/5 rendering a 10 s test clip")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=10", "-shortest", *small_encoder_args("4M"),
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)], check=True)
    words = [{"w": w, "s": 1.0 + i * 0.5, "e": 1.4 + i * 0.5}
             for i, w in enumerate("this is a test post from your gta six clipper".split())]
    render_clip(src, 0, 10, words, "GTA 6 CLIPPER TEST", Streamer(name="Test"), dict(cfg["render"], hook_seconds=10),
                out, prev, d / "work")
    cid = db.add_clip(session_id=0, streamer="TEST", platform="test", wall_start=time.time(), duration=10,
                      file=str(out), preview=str(prev), score=100, hook="GTA 6 CLIPPER TEST",
                      caption="Test post from my GTA 6 clipper, ignore", hashtags=[], yt_title="Clipper test",
                      reason="end-to-end test", status="test_pending")
    clip = db.clip(cid)
    say("2/5 sending it to Discord #clips")
    msg_id = n.clip_ready(clip, prev, needs_review=True)
    if msg_id:
        db.set_clip(cid, discord_msg_id=str(msg_id))
        n.ack(msg_id, f"🧪 **Clip #{cid} is a TEST.** React ✅ (or press Approve in the dashboard) to post it: "
                      f"TikTok + YouTube as **private**, Instagram as a **Story** (gone in 24h).")
    else:
        say("   Discord unavailable, approve it in the dashboard instead")
    say(f"3/5 waiting up to {wait_min} min for approval of clip #{cid} (✅ in Discord or Approve in the dashboard)")
    verdict, t0 = None, time.time()
    while time.time() - t0 < wait_min * 60 and not verdict:
        time.sleep(3)
        st = db.clip(cid)["status"]
        if st in ("test_approved", "rejected"):     # dashboard buttons (never 'approved': the live poster
            verdict = "approved" if st == "test_approved" else st   # would publish it publicly)
        elif msg_id:
            verdict = n.review_decision(msg_id)
    if verdict != "approved":
        db.set_clip(cid, status="rejected")
        say("cancelled" if verdict else "timed out, nothing posted")
        return {"posted": False}
    db.set_clip(cid, status="posting")
    say("4/5 approved, uploading to Post for Me")
    p = Poster(cfg, db, n)
    if api:
        p.api = api
    p.load_accounts()
    # X has no private posts, so the test leaves it out rather than post publicly
    targets = [(plat, a) for plat, accs in p.accounts.items() if plat != "x" for a in accs]
    if "x" in p.accounts:
        say("   X skipped: it has no private option, so a test would be public")
    if not targets:
        raise RuntimeError("no connected social accounts in Post for Me")
    private = {"tiktok": {"privacy_status": "private"}, "youtube": {"privacy_status": "private"},
               "instagram": {"placement": "stories"}}
    media = p.api.upload(out)
    confs = []
    for plat, a in targets:
        c = p._account_config(plat, a["id"], clip)
        c["configuration"].update(private.get(plat, {}))
        confs.append(c)
    post_id = p.api.create_post(clip["caption"], media, [a["id"] for _, a in targets], confs, f"test-{cid}")
    db.set_clip(cid, status="posted", posted_at=time.time(), pfm_post_id=post_id)
    say(f"5/5 post {post_id} created, waiting for the platforms (up to 10 min)")
    results = []
    for _ in range(40):
        results = p.api.results(post_id)
        if len(results) >= len(targets):
            break
        time.sleep(15)
    names = {a["id"]: f"{plat} @{a['username']}" for plat, a in targets}
    links = [(names.get(r.get("social_account_id"), r.get("social_account_id")),
              (r.get("platform_data") or {}).get("url", ""), bool(r.get("success")), str(r.get("error") or ""))
             for r in results]
    for name, url, ok, err in links or [("all", "", False, "no results yet: check the Post for Me dashboard")]:
        say(f"   {'✅' if ok else '❌'} {name}: {url or err}")
        if url or ok:
            db.log_post(cid, "test", name.split()[0], url, ok, err)
    if links:
        n.posted_links(clip, links)
    return {"posted": True, "links": links}


# ───────────────────────── your own videos ─────────────────────────
ORIGINAL_PROMPT = """You write captions for Blackframe, a GTA 6 news and clips account posting to TikTok, Instagram
Reels, YouTube Shorts and X. This is one of Blackframe's own videos, not a stream clip.

Headline on screen: {headline}
What the owner wants said: {notes}
What's said in the video: {transcript}

Write it the way the owner wrote the notes: plain, punchy, no claims beyond the notes and the transcript. Reply with
JSON only:
{{"caption": "one or two lines for TikTok/Instagram/YouTube, under 220 characters, may use one or two emojis",
  "hashtags": ["#GTA6", "... 6 to 9 relevant tags, no #fyp"],
  "yt_title": "YouTube Shorts title, under 90 characters"}}"""


def ai_caption(cfg, headline: str, notes: str, transcript: str) -> dict:
    key = cfg.env("ANTHROPIC_API_KEY")
    llm = cfg["analysis"]["llm"]
    if not key or not llm.get("enabled", True):
        raise RuntimeError("Claude is off or has no key")
    r = requests.post("https://api.anthropic.com/v1/messages",
                      headers={"x-api-key": key, "anthropic-version": llm.get("anthropic_version", "2023-06-01"),
                               "content-type": "application/json"},
                      json={"model": llm["model"], "max_tokens": 600, "messages": [{"role": "user", "content":
                            ORIGINAL_PROMPT.format(headline=headline, notes=notes or "(none)",
                                                   transcript=transcript[:3000] or "(no speech)")}]},
                      timeout=90)
    r.raise_for_status()
    text = "".join(b.get("text", "") for b in r.json()["content"] if b["type"] == "text")
    data = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
    return {"caption": str(data["caption"])[:400], "hashtags": [str(t) for t in data.get("hashtags", [])][:10],
            "yt_title": str(data.get("yt_title", headline))[:95]}


def make_original(cfg, db, n, analysis_cfg, say, src: Path, headline: str, notes: str = "") -> dict:
    from .analyze import load_audio, transcribe
    from .render import layout_for, probe, render_clip

    src = Path(src).expanduser()
    if not src.exists():
        raise FileNotFoundError(f"{src} not found")
    headline = re.sub(r"\s+", " ", headline).strip()
    if not headline:
        raise ValueError("a headline is required")
    info = probe(src)
    dur = info["duration"]
    if not 3 <= dur <= 180:
        raise ValueError(f"video is {dur:.0f} s long: Shorts and Reels take 3 s to 3 minutes")
    layout = layout_for(info)
    say(f"1/4 {dur:.0f} s video, {info['width']}x{info['height']}: using the {layout} layout")
    say("2/4 transcribing for on-screen captions")
    try:
        words = transcribe(load_audio(src), 0.0, analysis_cfg)
    except Exception as e:
        say(f"   no captions ({e})")
        words = []
    transcript = " ".join(w["w"] for w in words)
    say("3/4 writing the caption")
    try:
        meta = ai_caption(cfg, headline, notes, transcript)
    except Exception as e:
        say(f"   Claude unavailable ({e}), using your notes as the caption")
        meta = {"caption": (notes or headline)[:400], "hashtags": ["#GTA6", "#GTAVI", "#GTA", "#GamingNews"],
                "yt_title": headline[:95]}
    say("4/4 rendering 9:16 with the headline card")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    d = cfg.data_dir
    out, prev = d / "clips" / f"original_{stamp}.mp4", d / "previews" / f"original_{stamp}_preview.mp4"
    me = Streamer(name="Blackframe", layout=layout)
    render_clip(src, 0.0, dur, words, headline, me, dict(cfg["render"], hook_seconds=4), out, prev, d / "work")
    review = cfg["posting"]["mode"] == "review"
    cid = db.add_clip(session_id=0, streamer="Blackframe", platform="original", wall_start=time.time(),
                      duration=dur, file=str(out), preview=str(prev), score=100, hook=headline,
                      caption=meta["caption"], hashtags=meta["hashtags"], yt_title=meta["yt_title"],
                      reason="Your own video", status="pending_review" if review else "approved", kind="original")
    clip = db.clip(cid)
    msg_id = n.clip_ready(clip, prev, needs_review=review)
    if msg_id:
        db.set_clip(cid, discord_msg_id=str(msg_id))
    say(f"done: clip #{cid} is in Review" if review else f"done: clip #{cid} is queued to post")
    return {"clip": cid}
