"""Dashboard: a local web app (http://localhost:8787) served from inside the clipper process.

Same pattern as Plex / Sonarr / Home Assistant: the engine runs as a background service and the UI is a
page on localhost. Bound to 127.0.0.1 only; POSTs need a custom header (blocks cross-site requests) and the
Host header must be local (blocks DNS-rebinding).
"""
from __future__ import annotations

import json
import logging
import mimetypes
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .config import ROOT, SettingsError
from .jobs import JobManager
from .money import CampaignError, campaign_rows, submit_queue

log = logging.getLogger("gui")
STATIC = Path(__file__).resolve().parent / "static"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
CLIP_STATUSES = ("pending_review", "approved", "rejected", "posting", "posted", "failed", "expired",
                 "test_pending", "test_approved")


class Api:
    """Pure functions over the App: the HTTP layer below only routes to these (and tests call them directly)."""

    def __init__(self, app):
        self.app = app
        self.jobs = getattr(app, "job_manager", None) or JobManager(app)

    def state(self) -> dict:
        db, cfg = self.app.db, self.app.cfg
        counts = {r["status"]: r["n"] for r in db.all("SELECT status, COUNT(*) n FROM clips GROUP BY status")}
        posted_today = db.all("SELECT COUNT(*) n FROM clips WHERE status='posted' AND posted_at>?",
                              (time.time() - 86400,))[0]["n"]
        return {**self.app.snapshot(), "counts": counts, "posted_24h": posted_today,
                "mode": cfg["posting"]["mode"], "ai": bool(cfg.env("ANTHROPIC_API_KEY")),
                "settings": cfg.effective_settings(), "now": time.time()}

    def clips(self, statuses: list[str], limit: int = 60) -> list[dict]:
        statuses = [s for s in statuses if s in CLIP_STATUSES] or ["pending_review"]
        rows = self.app.db.all(f"SELECT * FROM clips WHERE status IN ({','.join('?' * len(statuses))}) "
                               f"ORDER BY created_at DESC LIMIT ?", (*statuses, int(limit)))
        for r in rows:
            r["hashtags"] = json.loads(r["hashtags"] or "[]") if isinstance(r["hashtags"], str) else r["hashtags"]
            r["preview_url"] = f"/media/previews/{Path(r['preview']).name}" if r.get("preview") else ""
            r["file_url"] = f"/media/clips/{Path(r['file']).name}" if r.get("file") else ""
            r["posts"] = self.app.db.all("SELECT id, platform, url, ok, error, posted_at, campaign, submitted_at, "
                                         "views FROM posts WHERE clip_id=?", (r["id"],))
            if r["status"] in ("pending_review", "approved") and (r.get("kind") or "clip") == "clip":
                r["campaign_hint"] = ", ".join(c["name"] for c in self.app.campaigns.for_row(r))
            r.pop("results", None)
        return rows

    # ── money ──
    def money(self) -> dict:
        m, db = self.app.money, self.app.db
        return {"platforms": m.platform_rows(), "refreshed_at": m.state().get("refreshed_at", 0),
                "campaigns": campaign_rows(self.app.campaigns, db), "submit": submit_queue(self.app.campaigns, db),
                "manual": m.manual(), "streamers": [s.name for s in self.app.cfg.streamers],
                "originals_30d": db.all("SELECT COUNT(*) n FROM clips WHERE kind='original' AND status='posted' "
                                        "AND posted_at>?", (time.time() - 30 * 86400,))[0]["n"],
                "clips_30d": db.all("SELECT COUNT(*) n FROM clips WHERE (kind IS NULL OR kind='clip') AND "
                                    "status='posted' AND posted_at>?", (time.time() - 30 * 86400,))[0]["n"]}

    def refresh_money(self) -> dict:
        threading.Thread(target=self.app.money.refresh, daemon=True, name="money-refresh").start()
        return {"ok": True}

    def feed_link(self, platform: str) -> dict:
        if platform not in ("tiktok", "instagram", "youtube", "x"):
            raise ValueError("unknown platform")
        if not self.app.poster:
            raise ValueError("posting isn't running yet")
        return {"url": self.app.poster.api.auth_url(platform)}

    def mark_submitted(self, post_id: int, submitted: bool = True) -> dict:
        row = self.app.db.all("SELECT * FROM posts WHERE id=?", (post_id,))
        if not row:
            raise KeyError(post_id)
        self.app.db.q("UPDATE posts SET submitted_at=? WHERE id=?", (time.time() if submitted else None, post_id))
        return self.app.db.all("SELECT * FROM posts WHERE id=?", (post_id,))[0]

    def inbox(self) -> Path:
        d = self.app.cfg.data_dir / "inbox"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def inbox_files(self) -> list[dict]:
        return [{"name": f.name, "mb": round(f.stat().st_size / 1e6, 1), "at": f.stat().st_mtime}
                for f in sorted(self.inbox().iterdir(), key=lambda f: -f.stat().st_mtime)
                if f.suffix.lower() in VIDEO_EXT][:30]

    def decide(self, cid: int, verdict: str) -> dict:
        clip = self.app.db.clip(cid)
        if not clip:
            raise KeyError(cid)
        if verdict not in ("approve", "reject"):
            raise ValueError("verdict must be approve or reject")
        if clip["status"] == "test_pending":
            new = "test_approved" if verdict == "approve" else "rejected"
        elif clip["status"] in ("pending_review", "rejected", "expired", "failed"):
            new = "approved" if verdict == "approve" else "rejected"
        else:
            raise ValueError(f"clip #{cid} is already {clip['status']}")
        self.app.db.set_clip(cid, status=new, created_at=time.time() if new == "approved" else clip["created_at"])
        if clip.get("discord_msg_id"):
            text = (f"✅ Clip #{cid} approved from the dashboard, queued for posting." if verdict == "approve"
                    else f"🗑️ Clip #{cid} binned from the dashboard.")
            threading.Thread(target=self.app.n.ack, args=(clip["discord_msg_id"], text), daemon=True).start()
        return self.app.db.clip(cid)

    def edit(self, cid: int, body: dict) -> dict:
        if not self.app.db.clip(cid):
            raise KeyError(cid)
        allowed = {"caption": 2000, "yt_title": 100}
        fields = {k: str(v)[:allowed[k]] for k, v in body.items() if k in allowed}
        if "hashtags" in body:
            tags = body["hashtags"] if isinstance(body["hashtags"], list) else re.split(r"[\s,]+", body["hashtags"])
            fields["hashtags"] = json.dumps(["#" + t.lstrip("#") for t in tags if t.strip("# ")][:12])
        if fields:
            self.app.db.set_clip(cid, **fields)
        return self.app.db.clip(cid)

    def accounts(self) -> list[dict]:
        p, cfg, db = self.app.poster, self.app.cfg, self.app.db
        out = []
        for plat, accs in (p.accounts.items() if p else []):
            for a in accs:
                used = db.posts_last_24h(a["id"])
                last = db.last_post_time(a["id"])
                gap = cfg["posting"]["min_minutes_between_posts"] * 60
                out.append({"platform": plat, "id": a["id"], "username": a["username"], "posts_24h": used,
                            "limit": cfg["posting"]["max_posts_per_day_per_account"], "last_post": last,
                            "next_slot": max(time.time(), last + gap) if used < cfg["posting"][
                                "max_posts_per_day_per_account"] else None})
        return out

    def logs(self, n: int = 300) -> list[str]:
        f = ROOT / "logs" / "clipper.log"
        if not f.exists():
            return []
        with f.open("rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 200_000))
            return fh.read().decode("utf-8", "replace").splitlines()[-n:]

    def start_job(self, body: dict) -> dict:
        kind = body.get("kind")
        J = self.jobs
        if kind == "analyze":
            src = str(body.get("source", "")).strip()
            if not src:
                raise ValueError("source (file path or URL) is required")
            job = J.start("analyze", f"Clip {Path(src).name or src}", J.analyze_source, src,
                          str(body.get("streamer", "")), str(body.get("start", "")), str(body.get("end", "")))
        elif kind == "health":
            job = J.start("health", "Health check", J.health)
        elif kind == "selftest":
            job = J.start("selftest", "Self-test", J.selftest, bool(body.get("live")))
        elif kind == "test_post":
            job = J.start("test_post", "Test post", J.test_post)
        elif kind == "original":
            name, headline = str(body.get("file", "")).strip(), str(body.get("headline", "")).strip()
            if not name or not headline:
                raise ValueError("pick a video and write a headline")
            f = Path(name).expanduser() if "/" in name else self.inbox() / Path(name).name
            if not f.exists():
                raise ValueError(f"{name} not found")
            job = J.start("original", f"Your video: {headline[:40]}", J.original, str(f), headline,
                          str(body.get("notes", ""))[:1000])
        else:
            raise ValueError(f"unknown job kind {kind}")
        return job.view()


class Handler(BaseHTTPRequestHandler):
    api: Api = None  # set by start_gui
    server_version = "GTA6Clipper"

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
            if u.path == "/api/state":
                return self._json(self.api.state())
            if u.path == "/api/clips":
                return self._json(self.api.clips((q.get("status", ["pending_review"])[0]).split(","),
                                                 int(q.get("limit", ["60"])[0])))
            if u.path == "/api/accounts":
                return self._json(self.api.accounts())
            if u.path == "/api/settings":
                return self._json(self.api.app.cfg.effective_settings())
            if u.path == "/api/jobs":
                return self._json(self.api.jobs.list())
            if u.path == "/api/money":
                return self._json(self.api.money())
            if u.path == "/api/inbox":
                return self._json(self.api.inbox_files())
            if u.path == "/api/logs":
                return self._json(self.api.logs(int(q.get("n", ["300"])[0])))
            if m := re.fullmatch(r"/media/(clips|previews)/([\w.\-]+\.mp4)", u.path):
                f = self.api.app.cfg.data_dir / m.group(1) / m.group(2)
                return self._file(f, "video/mp4") if f.exists() else self._err(404, "not found")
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
            if m := re.fullmatch(r"/api/clips/(\d+)/(approve|reject)", u.path):
                return self._json(self.api.decide(int(m.group(1)), m.group(2)))
            if m := re.fullmatch(r"/api/clips/(\d+)/edit", u.path):
                return self._json(self.api.edit(int(m.group(1)), body))
            if u.path == "/api/settings":
                return self._json(self.api.app.cfg.update_settings(body))
            if u.path == "/api/poll":
                self.api.app.poll_now()
                return self._json({"ok": True})
            if u.path == "/api/jobs":
                return self._json(self.api.start_job(body))
            if u.path == "/api/money/refresh":
                return self._json(self.api.refresh_money())
            if u.path == "/api/money/feed-link":
                return self._json(self.api.feed_link(str(body.get("platform", ""))))
            if u.path == "/api/money/followers":
                return self._json(self.api.app.money.set_followers(body))
            if u.path == "/api/campaigns":
                return self._json(self.api.app.campaigns.upsert(body))
            if m := re.fullmatch(r"/api/campaigns/([\w\-]+)/delete", u.path):
                return self._json({"deleted": self.api.app.campaigns.delete(m.group(1))})
            if m := re.fullmatch(r"/api/clips/(\d+)/repost", u.path):
                if not self.api.app.poster:
                    raise ValueError("posting isn't running")
                return self._json({"platforms": self.api.app.poster.repost_failed(int(m.group(1)))})
            if m := re.fullmatch(r"/api/posts/(\d+)/submitted", u.path):
                return self._json(self.api.mark_submitted(int(m.group(1)), bool(body.get("submitted", True))))
            return self._err(404, "not found")
        except KeyError as e:
            return self._err(404, f"no clip {e}")
        except (ValueError, SettingsError, CampaignError) as e:
            return self._err(400, str(e))
        except Exception as e:
            log.exception("POST %s failed", u.path)
            return self._err(500, str(e))


UPLOAD_MAX = 2_000_000_000


def _safe_name(name: str) -> str:
    stem, dot, ext = Path(name).name.rpartition(".")
    stem = re.sub(r"[^\w\-]+", "_", stem or "video").strip("_")[:60] or "video"
    return f"{stem}.{ext.lower()}" if dot else stem


def _upload(self, name: str):
    """Stream a video from the browser into data/inbox (raw body, no multipart)."""
    safe = _safe_name(name)
    if Path(safe).suffix.lower() not in VIDEO_EXT:
        return self._err(400, "upload an .mp4, .mov, .m4v, .webm or .mkv video")
    size = int(self.headers.get("Content-Length") or 0)
    if not 0 < size <= UPLOAD_MAX:
        return self._err(400, "video must be under 2 GB")
    dest = self.api.inbox() / safe
    if dest.exists():
        dest = dest.with_name(f"{dest.stem}_{int(time.time())}{dest.suffix}")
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
    return self._json({"name": dest.name, "mb": round(size / 1e6, 1)})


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
