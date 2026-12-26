"""Dashboard: a local web app (http://localhost:8787) served from inside the Blackframe process.

Same pattern as Plex / Sonarr / Home Assistant: the engine runs as a background service and the UI is a
page on localhost. Bound to 127.0.0.1 only; POSTs need a custom header (blocks cross-site requests) and the
Host header must be local (blocks DNS-rebinding).
"""
from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import platform
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import analyze
from .app import EDITABLE
from .config import ROOT, SettingsError
from .db import HUB_KINDS
from .jobs import MAX_BYTES, JobManager, free_name
from .maintenance import files_in_use
from .money import best_hours, top_posts
from .poster import slot_times
from .posts import (MEDIA_EXT, NAMES, PLATFORMS, VIDEO_EXT, caption_for, describe_media, media_missing, media_of,
                    options_of, platforms_of, problem, split_tags, title_of)
from .render import clean_ending, has_ending

log = logging.getLogger("gui")
STATIC = Path(__file__).resolve().parent / "static"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
STATUSES = ("pending_review", "approved", "rejected", "posting", "posted", "failed", "expired",
            "test_pending", "test_approved")


class Api:
    """Pure functions over the App: the HTTP layer below only routes to these (and tests call them directly)."""

    def __init__(self, app):
        self.app = app
        self._thumbs = threading.Semaphore(3)
        self.jobs = getattr(app, "job_manager", None) or JobManager(app)

    # ── overview ──
    def state(self) -> dict:
        db, cfg, p = self.app.db, self.app.cfg, self.app.poster
        counts = {r["status"]: r["n"] for r in db.all(f"SELECT status, COUNT(*) n FROM clips WHERE kind IN "
                                                      f"{HUB_KINDS} OR kind='test' GROUP BY status")}
        return {"counts": counts, "accounts": self.accounts(), "account_error": p.account_error if p else "",
                "ai": bool(cfg.env("ANTHROPIC_API_KEY")) and bool(cfg["analysis"]["llm"]["enabled"]),
                "ai_spent": round(analyze.spent_today(), 2), "settings": cfg.effective_settings(),
                "jobs_running": sum(1 for j in self.jobs.list() if j["status"] == "running"), "now": time.time()}

    def accounts(self) -> list[dict]:
        p, db = self.app.poster, self.app.db
        return [{"platform": plat, "id": a["id"], "username": a["username"], "posts_24h": db.posts_last_24h(a["id"]),
                 "limit": p.daily_limit(plat), "paused_until": max(0, p.paused_until(plat))}
                for plat, accs in (p.accounts.items() if p else []) for a in accs]

    # ── library ──
    def library(self) -> list[dict]:
        out = []
        for f in self.app.cfg.library.iterdir():
            if f.suffix.lower() in MEDIA_EXT and not f.name.startswith("."):
                st = f.stat()
                out.append({"ref": f"library/{f.name}", "name": f.name, "mb": round(st.st_size / 1e6, 1),
                            "at": st.st_mtime, "kind": "video" if f.suffix.lower() in VIDEO_EXT else "image"})
        return sorted(out, key=lambda f: -f["at"])

    def media_path(self, ref: str) -> Path:
        """"library/x.mp4" or "clips/y.mp4" → the file. Nothing outside those two folders can be named."""
        folder, _, name = str(ref).partition("/")
        roots = {"library": self.app.cfg.library, "clips": self.app.cfg.data_dir / "clips",
                 "previews": self.app.cfg.data_dir / "previews"}
        if folder not in roots or not name or "/" in name or "\\" in name or name.startswith(".") \
                or Path(name).suffix.lower() not in MEDIA_EXT:
            raise ValueError("unknown file")
        return roots[folder] / name

    def thumb(self, ref: str) -> Path:
        """A small still of a photo or video, made once and kept in data/work until the daily clean-up."""
        src = self.media_path(ref)
        if not src.is_file():
            raise ValueError("not found")
        st = src.stat()
        key = hashlib.sha1(f"{src}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:20]
        out = self.app.cfg.data_dir / "work" / f"thumb_{key}.jpg"
        if out.is_file():
            return out
        with self._thumbs:                             # a long library shouldn't start fifty ffmpegs at once
            for at in (["0.5", "0"] if src.suffix.lower() in VIDEO_EXT else ["0"]):
                if out.is_file():
                    break
                tmp = out.with_name(f"{out.stem}_{threading.get_ident()}.tmp")
                subprocess.run(["ffmpeg", "-y", "-v", "error", *(["-ss", at] if at != "0" else []), "-i", str(src),
                                "-frames:v", "1", "-vf", "scale='min(480,iw)':-2", "-q:v", "4", "-f", "image2",
                                "-c:v", "mjpeg", str(tmp)], capture_output=True, timeout=30)
                if tmp.is_file() and tmp.stat().st_size:
                    tmp.replace(out)
                else:
                    tmp.unlink(missing_ok=True)
        if not out.is_file():
            raise ValueError("no picture in this file")
        return out

    def media_ref(self, file: str) -> str:
        f = Path(file)
        return f"library/{f.name}" if f.parent == self.app.cfg.library else f"clips/{f.name}"

    def delete_media(self, ref: str) -> dict:
        if not str(ref).startswith("library/"):
            raise ValueError("only library files can be deleted")
        f = self.media_path(ref)
        if str(f) in files_in_use(self.app.db):
            raise ValueError("a post that hasn't gone out yet uses this file")
        f.unlink(missing_ok=True)
        return {"ok": True}

    # ── posts ──
    def view(self, r: dict) -> dict:
        media = media_of(r)
        return {"id": r["id"], "status": r["status"], "kind": r.get("kind"), "title": title_of(r),
                "yt_title": r.get("yt_title") or "", "hook": r.get("hook") or "", "caption": r.get("caption") or "",
                "hashtags": json.loads(r["hashtags"] or "[]"), "platforms": platforms_of(r),
                "options": options_of(r), "scheduled_at": r.get("scheduled_at"), "created_at": r["created_at"],
                "posted_at": r["posted_at"], "score": r["score"], "reason": r["reason"] or "",
                "error": (r["results"] or "")[:300] if r["status"] == "failed" else "",
                "media": [{"ref": self.media_ref(m["file"]), "kind": m["kind"], "duration": m.get("duration") or 0,
                           "exists": Path(m["file"]).is_file()} for m in media],
                "posts": self.app.db.all("SELECT id, platform, url, ok, error, posted_at, views FROM posts WHERE "
                                         "clip_id=? ORDER BY id", (r["id"],))}

    def posts(self, statuses: list[str], limit: int = 60, old: bool = False) -> list[dict]:
        """Posts made in the hub. `old` lists the ones from before it instead."""
        statuses = [s for s in statuses if s in STATUSES] or ["pending_review"]
        kinds = "kind NOT IN ('post','cut','test')" if old else "kind IN ('post','cut','test')"
        rows = self.app.db.all(f"SELECT * FROM clips WHERE {kinds} AND status IN ({','.join('?' * len(statuses))}) "
                               f"ORDER BY COALESCE(posted_at, created_at) DESC LIMIT ?", (*statuses, int(limit)))
        return [self.view(r) for r in rows]

    def plan(self) -> dict:
        """Everything still to go out, in order, with the time each queued post will get."""
        db, cfg, p = self.app.db, self.app.cfg, self.app.poster
        timed = db.all("SELECT * FROM clips WHERE status IN ('approved','posting') AND scheduled_at IS NOT NULL")
        queued = p.queue() if p else db.all("SELECT * FROM clips WHERE status='approved' AND scheduled_at IS NULL "
                                            "ORDER BY created_at, id")
        slots = p.next_slots() if p else slot_times(cfg["posting"]["slots"], time.time())
        now = time.time()
        due = [t for t in slots if t <= now][-1:]         # several missed slots still send only one post
        slots = due + [t for t in slots if t > now]
        items = [{**self.view(r), "at": r["scheduled_at"], "queued": False} for r in timed]
        items += [{**self.view(r), "at": max(now, slots[i]) if i < len(slots) else None, "queued": True}
                  for i, r in enumerate(queued)]
        items += [{**self.view(r), "at": now, "queued": False} for r in
                  db.all("SELECT * FROM clips WHERE status='posting' AND scheduled_at IS NULL")]
        items.sort(key=lambda i: i["at"] or 9e12)
        return {"items": items, "slots": [t for t in slots if t > now and t < now + 7 * 86400]}

    def _fields(self, body: dict) -> dict:
        """The composer's form → a clips row (without its status)."""
        media = [describe_media(self.media_path(r)) for r in body.get("media") or []]
        captions = {k: str(v).strip()[:5000] for k, v in (body.get("captions") or {}).items()
                    if k in PLATFORMS and str(v).strip()}
        f = {"caption": str(body.get("caption") or "").strip()[:5000], "hook": "",
             "yt_title": re.sub(r"\s+", " ", str(body.get("title") or "")).strip()[:95],
             "hashtags": split_tags(body.get("hashtags") or "")[:15], "media": media,
             "platforms": [x for x in PLATFORMS if x in (body.get("platforms") or [])],
             "options": {"ai": bool(body.get("ai")), "paid": bool(body.get("paid")), "story": bool(body.get("story")),
                         "captions": captions},
             "file": media[0]["file"] if media else "", "preview": "",
             "duration": max((m["duration"] for m in media), default=0)}
        f["yt_title"] = title_of(f)          # stored, so the same title is never uploaded to YouTube twice
        return f

    def check(self, body: dict) -> dict:
        """Per platform: can it take this post, and exactly what text will it show."""
        f, p = self._fields(body), self.app.cfg["posting"]
        poster = self.app.poster
        linked = {k for k, v in poster.accounts.items() if v} if poster else set()
        out = {}
        for plat in PLATFORMS:
            why = problem(plat, f["media"], f["caption"] or f["options"]["captions"].get(plat, ""),
                          float(p["x_max_seconds"]), f["options"]["story"])
            if linked and plat not in linked:
                why = f"{NAMES[plat]} isn't connected in Post for Me"
            out[plat] = {"problem": why, "text": caption_for(plat, f, p.get("default_hashtags") or "")}
        return {"platforms": out, "title": f["yt_title"]}

    def save(self, body: dict) -> dict:
        """Create or change a post. `when`: draft | queue | now | a timestamp."""
        f, when = self._fields(body), body.get("when", "draft")
        if not f["media"] and not f["caption"] and not f["options"]["captions"]:
            raise ValueError("add a photo or video, or write something")
        if when == "draft":
            status, at = "pending_review", None
        else:
            if not f["platforms"]:
                raise ValueError("pick at least one platform")
            checks = self.check(body)["platforms"]
            bad = [checks[x]["problem"] for x in f["platforms"] if checks[x]["problem"]]
            if bad:
                raise ValueError("; ".join(bad))
            status = "approved"
            at = None if when == "queue" else time.time() if when == "now" else float(when)
            if at and when != "now" and at < time.time() - 60:
                raise ValueError("that time has already passed")
        f.update(status=status, scheduled_at=at, reason="", results="")
        if body.get("id"):
            old = self.app.db.clip(int(body["id"]))
            if not old:
                raise KeyError(body["id"])
            f["id"] = old["id"]
            if old["status"] == "approved" and status == "approved":
                f["created_at"] = old["created_at"]          # an edit keeps its place in the queue
        fmt = body.get("format") or {}
        ending = clean_ending(*[(fmt.get("ending") or {}).get(k) for k in ("question", "follow")])
        if fmt.get("on") or ending:
            if len(f["media"]) != 1 or f["media"][0]["kind"] != "video":
                raise ValueError("only a single video can be reformatted or given an ending")
            if f["media"][0]["duration"] > 600:
                raise ValueError("videos over 10 minutes can't be reformatted or given an ending: cut it into clips "
                                 "from the Library")
            if has_ending(f["media"][0]["file"]):
                ending = None
        if fmt.get("on") or ending:
            f["hook"] = str(fmt.get("headline") or "").strip()[:80] if fmt.get("on") else ""
            layout = "" if not fmt.get("on") else "fill" if fmt.get("layout") == "fill" else "fit"
            job = self.jobs.start("format", f"Formatting: {f['yt_title'][:50]}", self.jobs.format_post, f,
                                  f["hook"], bool(fmt.get("on") and fmt.get("captions")), layout, ending, exclusive=False)
            return {"job": job.id}
        return {"id": self.app.save_post(f)}

    def act(self, cid: int, action: str) -> dict:
        """approve (→ queue) · now · draft · delete, for a post that hasn't gone out."""
        c, db = self.app.db.clip(cid), self.app.db
        if not c:
            raise KeyError(cid)
        if c["status"] == "test_pending":
            if action not in ("approve", "delete"):
                raise ValueError("a test post can only be approved or deleted")
            db.set_clip(cid, status="test_approved" if action == "approve" else "rejected")
            return {"id": cid}
        fields = {"approve": {"status": "approved", "scheduled_at": None, "created_at": time.time()},
                  "now": {"status": "approved", "scheduled_at": time.time()},
                  "draft": {"status": "pending_review", "scheduled_at": None},
                  "delete": {"status": "rejected", "scheduled_at": None, "created_at": time.time()}}.get(action)
        if not fields:
            raise ValueError("unknown action")
        if action in ("approve", "now"):
            if media_missing(c):
                raise ValueError("its photo or video has been deleted")
            x_max = float(self.app.cfg["posting"]["x_max_seconds"])
            if all(problem(p, media_of(c), c["caption"] or "", x_max) for p in platforms_of(c)):
                raise ValueError("none of its platforms can take it: edit it first")
            fields["results"] = ""
        if action == "draft" and c["status"] == "rejected" and media_missing(c):
            raise ValueError("its photo or video has been deleted")
        done = db.q(f"UPDATE clips SET {','.join(k + '=?' for k in fields)} WHERE id=? AND status IN {EDITABLE}",
                    (*fields.values(), cid))
        if not done.rowcount:
            raise ValueError(f"#{cid} is already {'going out' if c['status'] == 'posting' else c['status']}")
        if c.get("discord_msg_id") and action in ("approve", "delete"):
            text = f"✅ Draft #{cid} added to the queue." if action == "approve" else f"🗑️ Draft #{cid} binned."
            threading.Thread(target=self.app.n.ack, args=(c["discord_msg_id"], text), daemon=True).start()
        return {"id": cid}

    def caption(self, body: dict) -> dict:
        media = [describe_media(self.media_path(r)) for r in body.get("media") or []]
        return analyze.write_caption(self.app.cfg, media, str(body.get("notes") or ""))

    # ── AI videos ──
    def studio_view(self, proj: dict) -> dict:
        """A project for the page: file paths become media refs."""
        st, scenes = self.app.studio, []
        for s in proj["scenes"]:
            f = Path(s["media"]) if s["media"] else None
            scenes.append({**s, "media": {"ref": self.media_ref(s["media"]), "exists": f.is_file(), "kind":
                           "video" if f.suffix.lower() in VIDEO_EXT else "image"} if f else None,
                           "missing": st.missing(s)})
        post = self.app.db.clip(proj["post"]) if proj.get("post") else None
        return {**proj, "scenes": scenes, "post_status": post["status"] if post else ""}

    def studio_list(self) -> list[dict]:
        return [self.studio_view(p) for p in self.app.studio.list()]

    def studio_account(self, fresh: bool = False) -> dict:
        from .studio import voices
        st = self.app.studio
        s = {k: v for k, v in st.hf.status(fresh).items() if k != "models"}
        return {**s, "models": st.models(), "voices": voices()}

    def studio_do(self, what: str, body: dict) -> dict | list:
        st, pid = self.app.studio, str(body.get("id") or "")
        if what == "ideas":
            return {"ideas": st.ideas(str(body.get("hint") or ""))}
        if what == "plan":
            return self.studio_view(st.plan(str(body.get("idea") or ""), str(body.get("look") or ""),
                                            int(body.get("seconds") or 30), str(body.get("mix") or "mix")))
        if what == "clips":
            return self.studio_view(st.from_clips([self.media_path(r) for r in body.get("media") or []]))
        if what == "save":
            return self.studio_view(st.save(body))
        if what == "media":
            return self.studio_view(st.set_media(pid, str(body.get("scene")), self.media_path(body.get("ref", ""))))
        if what == "quote":
            return st.quote(pid, body.get("scenes"))
        if what == "delete":
            st.delete(pid)
            return {"ok": True}
        if what == "workspace":
            st.hf.pick_workspace(str(body.get("workspace") or ""))
            return {"ok": True}
        raise ValueError("unknown action")

    # ── results ──
    def results(self) -> dict:
        m, db = self.app.money, self.app.db
        return {"platforms": m.platform_rows(), "refreshed_at": m.state().get("refreshed_at", 0),
                "top": top_posts(db), "hours": best_hours(db)}

    def refresh_results(self) -> dict:
        threading.Thread(target=self.app.money.refresh, daemon=True, name="results-refresh").start()
        return {"ok": True}

    def connect_link(self, platform: str) -> dict:
        if platform not in PLATFORMS:
            raise ValueError("unknown platform")
        if not self.app.poster:
            raise ValueError("posting isn't running yet")
        return {"url": self.app.poster.api.auth_url(platform)}

    def set_key(self, body: dict) -> dict:
        name, value = str(body.get("name")), str(body.get("value") or "")
        self.app.cfg.set_key(name, value)
        if name == "POST_FOR_ME_API_KEY" and self.app.poster:
            self.app.poster.use_key(value.strip())
            if self.app.poster.account_error:
                raise ValueError(f"Key saved, but: {self.app.poster.account_error}")
        return {"ok": True}

    def logs(self, n: int = 300) -> list[str]:
        f = ROOT / "logs" / "clipper.log"
        if not f.exists():
            return []
        with f.open("rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 200_000))
            return fh.read().decode("utf-8", "replace").splitlines()[-n:]

    def start_job(self, body: dict) -> dict:
        kind, J = body.get("kind"), self.jobs
        if kind == "import":
            url = str(body.get("url", "")).strip()
            if not re.match(r"https?://", url):
                raise ValueError("paste a link that starts with https://")
            job = J.start("import", f"Import {url[:60]}", J.import_link, url)
        elif kind == "cut":
            f = self.media_path(str(body.get("media", "")))
            if not f.is_file():
                raise ValueError("pick a video from the library")
            job = J.start("cut", f"Clips from {f.name[:50]}", J.cut, str(f), str(body.get("notes", ""))[:1000],
                          {"ai": bool(body.get("ai"))}, "fill" if body.get("layout") == "fill" else "fit")
        elif kind == "make":
            pid, approved = str(body.get("id")), float(body.get("credits", -1))
            if approved < 0:
                raise ValueError("the credits have to be approved first")
            title = self.app.studio.load(pid)["title"]
            job = J.start("make", f"Making scenes: {title[:50]}", self.app.studio.make, pid, body.get("scenes"), approved)
        elif kind == "build":
            title = self.app.studio.load(str(body.get("id")))["title"]
            job = J.start("build", f"Building: {title[:50]}", self.app.studio.build, str(body["id"]))
        elif kind == "hf_install":
            job = J.start("hf_install", "Install Higgsfield's tool", self.app.studio.install_tool)
        elif kind == "hf_signin":
            job = J.start("hf_signin", "Sign in to Higgsfield", self.app.studio.sign_in)
        elif kind == "health":
            job = J.start("health", "Connection check", J.health)
        elif kind == "selftest":
            job = J.start("selftest", "Self-test", J.selftest, bool(body.get("live")))
        elif kind == "test_post":
            job = J.start("test_post", "Test post", J.test_post)
        else:
            raise ValueError(f"unknown job kind {kind}")
        return job.view()

    def open_library(self) -> dict:
        if platform.system() == "Darwin":
            subprocess.Popen(["open", str(self.app.cfg.library)])
        return {"path": str(self.app.cfg.library)}


class Handler(BaseHTTPRequestHandler):
    api: Api = None  # set by start_gui
    server_version = "Blackframe"

    def log_message(self, fmt, *args):
        log.debug(fmt, *args)

    # ── helpers ──
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
        return host in LOCAL_HOSTS

    def _json(self, obj, code=200):
        data = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _err(self, code, msg):
        self._json({"error": msg}, code)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise ValueError("body too large")
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _file(self, path: Path, ctype: str | None = None):
        size = path.stat().st_size
        ctype = ctype or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        if rng and (m := re.match(r"bytes=(\d*)-(\d*)", rng)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(256 * 1024, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    # ── routes ──
    def do_GET(self):
        if not self._host_ok():
            return self._err(403, "dashboard is local-only")
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                return self._file(STATIC / "index.html", "text/html; charset=utf-8")
            api = self.api
            if u.path == "/api/state":
                return self._json(api.state())
            if u.path == "/api/posts":
                return self._json(api.posts(q.get("status", ["pending_review"])[0].split(","),
                                            int(q.get("limit", ["60"])[0]), old=q.get("old", ["0"])[0] == "1"))
            if u.path == "/api/plan":
                return self._json(api.plan())
            if u.path == "/api/library":
                return self._json(api.library())
            if u.path == "/api/jobs":
                return self._json(api.jobs.list())
            if u.path == "/api/results":
                return self._json(api.results())
            if u.path == "/api/studio":
                return self._json(api.studio_list())
            if u.path == "/api/studio/account":
                return self._json(api.studio_account(q.get("fresh", ["0"])[0] == "1"))
            if u.path == "/api/logs":
                return self._json(api.logs(int(q.get("n", ["300"])[0])))
            if u.path.startswith("/thumb/"):
                try:
                    return self._file(self.api.thumb(unquote(u.path[len("/thumb/"):])))
                except (ValueError, subprocess.TimeoutExpired):
                    return self._err(404, "not found")
            if u.path.startswith("/media/"):
                try:
                    f = api.media_path(unquote(u.path[len("/media/"):]))
                except ValueError:
                    return self._err(404, "not found")
                return self._file(f) if f.is_file() else self._err(404, "not found")
            return self._err(404, "not found")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            log.exception("GET %s failed", u.path)
            return self._err(500, str(e))

    def do_POST(self):
        if not self._host_ok():
            return self._err(403, "dashboard is local-only")
        if self.headers.get("X-Clipper") != "1":
            return self._err(403, "missing X-Clipper header")
        u = urlparse(self.path)
        if u.path == "/api/upload":
            return self._upload(parse_qs(u.query).get("name", [""])[0])
        try:
            body = self._body()
            api = self.api
            if u.path == "/api/posts":
                return self._json(api.save(body))
            if u.path == "/api/posts/check":
                return self._json(api.check(body))
            if m := re.fullmatch(r"/api/posts/(\d+)/(approve|now|draft|delete)", u.path):
                return self._json(api.act(int(m.group(1)), m.group(2)))
            if m := re.fullmatch(r"/api/posts/(\d+)/again", u.path):
                if not api.app.poster:
                    raise ValueError("posting isn't running")
                return self._json({"platforms": api.app.poster.repost_failed(int(m.group(1)))})
            if m := re.fullmatch(r"/api/studio/(\w+)", u.path):
                return self._json(api.studio_do(m.group(1), body))
            if u.path == "/api/caption":
                return self._json(api.caption(body))
            if u.path == "/api/library/delete":
                return self._json(api.delete_media(str(body.get("ref", ""))))
            if u.path == "/api/library/open":
                return self._json(api.open_library())
            if u.path == "/api/settings":
                return self._json(api.app.cfg.update_settings(body))
            if u.path == "/api/keys":
                return self._json(api.set_key(body))
            if u.path == "/api/jobs":
                return self._json(api.start_job(body))
            if u.path == "/api/results/refresh":
                return self._json(api.refresh_results())
            if u.path == "/api/results/followers":
                return self._json(api.app.money.set_followers(body))
            if u.path == "/api/connect":
                return self._json(api.connect_link(str(body.get("platform", ""))))
            return self._err(404, "not found")
        except KeyError as e:
            return self._err(404, f"no post or project {e}")
        except (ValueError, SettingsError) as e:
            return self._err(400, str(e))
        except Exception as e:
            log.exception("POST %s failed", u.path)
            return self._err(500, str(e))


def _upload(self, name: str):
    """Stream a photo or video from the browser into the library (raw body, no multipart)."""
    if Path(name).suffix.lower() not in MEDIA_EXT:
        return self._err(400, "use an mp4, mov, webm or mkv video, or a jpg, png or webp image")
    size = int(self.headers.get("Content-Length") or 0)
    if not 0 < size <= MAX_BYTES:
        return self._err(400, "files must be under 2 GB")
    dest = free_name(self.api.app.cfg.library, name)
    tmp = dest.with_suffix(dest.suffix + ".part")
    left = size
    try:
        with tmp.open("wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(1 << 20, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        return self._err(500, f"could not save the upload: {e}")
    if left:
        tmp.unlink(missing_ok=True)
        return self._err(400, "upload was cut off, try again")
    tmp.replace(dest)
    try:
        info = describe_media(dest)
    except ValueError as e:
        dest.unlink(missing_ok=True)
        return self._err(400, str(e))
    return self._json({"ref": f"library/{dest.name}", "name": dest.name, "kind": info["kind"],
                       "duration": info["duration"]})


Handler._upload = _upload


def start_gui(app, host: str | None = None, port: int | None = None) -> ThreadingHTTPServer:
    g = app.cfg.raw.get("gui", {})
    host = host or g.get("host", "127.0.0.1")
    port = g.get("port", 8787) if port is None else port
    handler = type("BoundHandler", (Handler,), {"api": Api(app)})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True, name="gui").start()
    log.info("dashboard on http://localhost:%d", srv.server_address[1])
    return srv
