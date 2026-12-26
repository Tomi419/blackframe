"""Background jobs the dashboard starts: import from a link, cut a long video into clips, format a post,
test post, connection checks, self-test."""
from __future__ import annotations

import itertools
import logging
import re
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests

from .analyze import brand_ctx, load_audio, transcribe
from .config import ROOT
from .posts import MEDIA_EXT, VIDEO_EXT, describe_media, split_tags
from .render import ENDING, add_ending, clean, render_clip

# YouTube makes downloaders solve a JavaScript challenge: Deno runs it, and this lets yt-dlp fetch the
# solver script it needs (it is also installed with the yt-dlp-ejs package).
YTDLP_EXTRA = ["--remote-components", "ejs:github"]

log = logging.getLogger("jobs")
MAX_BYTES = 2_000_000_000


def free_name(folder: Path, name: str) -> Path:
    """A path in `folder` for `name`, made safe and never overwriting what's there."""
    p = Path(name)
    stem = re.sub(r"[^\w\-]+", "_", p.stem).strip("_")[:60] or "file"
    dest, i = folder / f"{stem}{p.suffix.lower()}", 1
    while dest.exists():
        i += 1
        dest = folder / f"{stem}_{i}{p.suffix.lower()}"
    return dest


def download(url: str, folder: Path, say=lambda t: None) -> Path:
    """Save the photo or video behind a link: a direct file link (what AI video tools give you) as it is, any
    other page through yt-dlp."""
    if not re.match(r"https?://", url):
        raise ValueError("paste a link that starts with https://")
    types = {"video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm", "image/jpeg": ".jpg",
             "image/png": ".png", "image/webp": ".webp"}
    try:
        with requests.get(url, stream=True, timeout=30) as r:
            r.raise_for_status()
            name = Path(unquote(urlparse(url).path)).name
            ext = Path(name).suffix.lower()
            kind = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if ext not in MEDIA_EXT or kind.startswith("text/"):
                ext = types.get(kind, "")
            if ext:
                dest = free_name(folder, (Path(name).stem or "download") + ext)
                tmp, size = dest.with_name(dest.name + ".part"), 0
                say(f"downloading {dest.name}")
                try:
                    with tmp.open("wb") as f:
                        for chunk in r.iter_content(1 << 20):
                            size += len(chunk)
                            if size > MAX_BYTES:
                                raise ValueError("that file is over 2 GB")
                            f.write(chunk)
                    tmp.replace(dest)
                finally:
                    tmp.unlink(missing_ok=True)
                return dest
    except requests.RequestException as e:
        log.info("not a direct file link (%s), trying yt-dlp", e)
    say("reading the page for a video")
    tag = f"dl{int(time.time())}"
    r = subprocess.run([sys.executable, "-m", "yt_dlp", *YTDLP_EXTRA, "-q", "--no-playlist", "--no-part",
                        "--restrict-filenames", "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
                        "--merge-output-format", "mp4", "-o", str(folder / f".{tag}.%(ext)s"),
                        "--print", "after_move:title", "--", url], capture_output=True, text=True)
    got = [f for f in folder.glob(f".{tag}.*") if f.suffix.lower() in VIDEO_EXT]
    if r.returncode or not got:
        for f in folder.glob(f".{tag}.*"):
            f.unlink(missing_ok=True)
        why = (r.stderr or r.stdout or "no video found there").strip().splitlines()
        raise RuntimeError(f"download failed: {why[-1][:300] if why else 'no video found there'}")
    title = (r.stdout.strip().splitlines() or ["download"])[-1]
    dest = free_name(folder, title.replace(".", " ").replace("/", " ") + got[0].suffix)
    got[0].replace(dest)
    return dest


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

    def start(self, kind: str, title: str, fn, *args, exclusive: bool = True) -> Job:
        with self.lock:
            if exclusive and any(j.kind == kind and j.status == "running" for j in self.jobs.values()):
                raise ValueError("one of these is already running: wait for it to finish")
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
    def import_link(self, job: Job, url: str) -> dict:
        f = download(url, self.app.cfg.library, job.say)
        try:
            info = describe_media(f)
        except ValueError:
            f.unlink(missing_ok=True)
            raise
        job.say(f"saved to your library: {f.name} ({info['kind']})")
        return {"name": f.name}

    def cut(self, job: Job, file: str, notes: str = "", options: dict | None = None, layout: str = "fit"):
        """Cut a long video of yours into shorts: each good moment becomes a 9:16 draft with a headline and
        word-by-word captions."""
        app, cfg = self.app, self.app.cfg
        a, src = cfg["analysis"], Path(file)
        info = describe_media(src)
        if info["kind"] != "video" or info["duration"] < 30:
            raise ValueError("pick a video of 30 seconds or longer")
        work = cfg.data_dir / "jobs" / f"job{job.id}-{time.strftime('%Y%m%d-%H%M%S')}"
        work.mkdir(parents=True, exist_ok=True)
        job.say(f"{info['duration'] / 60:.0f}-minute video: splitting it up")
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
                        "-f", "segment", "-segment_time", str(a["chunk_seconds"]), "-reset_timestamps", "1",
                        str(work / "chunk_%03d.mkv")], capture_output=True, text=True)
        if r.returncode:
            raise ValueError("this video couldn't be split up" + (
                ": it has no sound, and moments are found by listening" if "matches no streams" in r.stderr
                else f": {r.stderr.strip()[-200:]}"))
        chunks = sorted(work.glob("chunk_*.mkv"))
        if len(chunks) > a["max_chunks_per_video"]:
            job.say(f"only looking at the first {a['max_chunks_per_video']} of {len(chunks)} parts, to keep AI cost low")
            chunks = chunks[: a["max_chunks_per_video"]]
        made, sid = [], app.db.start_session("Blackframe", "cut", src.name[:200], src.stem[:200], "")
        ctx = {**brand_ctx(cfg), "title": src.stem.replace("_", " "), "notes": notes[:800] or "(nothing given)"}
        try:
            for i, ch in enumerate(chunks):
                job.say(f"finding moments in part {i + 1} of {len(chunks)}")
                for p in app.analyzer.analyze(ch, ctx):
                    clip = self._draft(sid, ch, i * a["chunk_seconds"], p, options or {}, layout)
                    made.append(clip["id"])
                    job.say(f"draft #{clip['id']}: {clip['hook'] or clip['caption']} (score {clip['score']:.0f})")
        finally:
            app.db.end_session(sid)
            for f in work.iterdir():
                f.unlink(missing_ok=True)
        job.say(f"done: {len(made)} drafts" if made else "done: nothing scored high enough. A lower minimum score "
                                                         "in Settings lets more through.")
        return {"clips": made}

    def _draft(self, sid: int, src: Path, offset: float, p: dict, options: dict, layout: str) -> dict:
        app, cfg, d = self.app, self.app.cfg, self.app.cfg.data_dir
        name = f"cut{sid}_{int(offset + p['start']):06d}_end"
        out, prev = d / "clips" / f"{name}.mp4", d / "previews" / f"{name}_preview.mp4"
        hook = clean(p.get("hook", ""))
        render_clip(src, p["start"], p["end"], p["words"], hook, layout, cfg["render"], out, prev, d / "work",
                    ENDING)
        review = cfg["posting"]["mode"] == "review"
        cid = app.db.add_clip(session_id=sid, streamer="Blackframe", platform="cut", kind="cut",
                              wall_start=offset + p["start"], duration=p["end"] - p["start"], file=str(out),
                              preview=str(prev), media=[describe_media(out)], score=float(p.get("score", 0)), hook=hook,
                              caption=clean(p.get("caption", "")), hashtags=split_tags(p.get("hashtags", [])),
                              yt_title=clean(p.get("yt_title", ""))[:95], reason=p.get("reason", ""), options=options,
                              status="pending_review" if review else "approved")
        clip = app.db.clip(cid)
        msg_id = app.n.clip_ready(clip, prev, needs_review=review)
        if msg_id:
            app.db.set_clip(cid, discord_msg_id=str(msg_id))
        return clip

    def format_post(self, job: Job, fields: dict, headline: str, captions: bool, layout: str,
                    ending: tuple[str, str] | None = None):
        """Make a post's video vertical, with a headline and word-by-word captions if asked, and add the ending, then
        save the post. No layout: the video keeps its shape and only gets the ending."""
        try:
            return self._format(job, fields, headline, captions, layout, ending)
        except Exception:                      # never lose what was written, and never post a video that isn't right
            cid = self.app.save_post({**fields, "status": "pending_review", "scheduled_at": None})
            job.say(f"the video couldn't be made, so #{cid} is in Drafts with the original")
            raise

    def _format(self, job: Job, fields: dict, headline: str, captions: bool, layout: str, ending):
        app, cfg, d = self.app, self.app.cfg, self.app.cfg.data_dir
        src = fields["media"][0]
        words = []
        if captions:
            job.say("listening for speech")
            try:
                words = transcribe(load_audio(Path(src["file"])), 0.0, cfg["analysis"])
            except Exception as e:
                job.say(f"no captions: {e}")
            if not words:
                job.say("no speech found, so no captions")
        job.say("rendering 9:16" if layout else "adding the ending")
        name = f"post_{time.strftime('%Y%m%d-%H%M%S')}_{job.id}{'_end' if ending else ''}"
        out, prev = d / "clips" / f"{name}.mp4", d / "previews" / f"{name}_preview.mp4"
        if layout:
            render_clip(Path(src["file"]), 0.0, src["duration"], words, headline, layout, cfg["render"], out, prev,
                        d / "work", ending)
        else:
            add_ending(Path(src["file"]), src["duration"], ending, cfg["render"], out, d / "work")
        cid = self.app.save_post({**fields, "media": [describe_media(out)], "file": str(out),
                                  "preview": str(prev) if layout else ""})
        job.say(f"done: #{cid} is saved")
        return {"clip": cid}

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
    """Render a test video → #drafts (+ dashboard) → on ✅ post it (TikTok/YouTube private, IG Story) → links."""
    from .poster import Poster
    from .render import small_encoder_args

    d = cfg.data_dir
    src, out, prev = d / "work" / "test_src.mp4", d / "clips" / "TEST_post.mp4", d / "previews" / "TEST_post_prev.mp4"
    say("1/5 rendering a 10 s test video")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=10", "-shortest", *small_encoder_args("4M"),
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)], check=True)
    words = [{"w": w, "s": 1.0 + i * 0.5, "e": 1.4 + i * 0.5}
             for i, w in enumerate("this is a test post from blackframe".split())]
    render_clip(src, 0, 10, words, "BLACKFRAME TEST", "fit", dict(cfg["render"], hook_seconds=10),
                out, prev, d / "work")
    cid = db.add_clip(session_id=0, streamer="TEST", platform="test", wall_start=time.time(), duration=10,
                      file=str(out), preview=str(prev), score=100, hook="BLACKFRAME TEST",
                      caption="Test post, please ignore", hashtags=[], kind="test", platforms=["tiktok", "instagram", "youtube"], yt_title="Blackframe test",
                      reason="end-to-end test", status="test_pending")
    clip = db.clip(cid)
    say("2/5 sending it to Discord #drafts")
    msg_id = n.clip_ready(clip, prev, needs_review=True)
    if msg_id:
        db.set_clip(cid, discord_msg_id=str(msg_id))
        n.ack(msg_id, f"🧪 **#{cid} is a TEST.** React ✅ (or press Approve in Drafts) to post it: "
                      f"TikTok + YouTube as **private**, Instagram as a **Story** (gone in 24h).")
    else:
        say("   Discord unavailable, approve it in Drafts instead")
    say(f"3/5 waiting up to {wait_min} min for approval of test #{cid} (✅ in Discord or Approve in Drafts)")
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
    media = [p.api.upload(out)]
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
        n.posted_links("Test post", cid, links)
    return {"posted": True, "links": links}
