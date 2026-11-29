"""Orchestrator: live monitor → per-stream session (recorder + chat) → analysis worker → render → queue."""
from __future__ import annotations

import logging
import queue
import re
import threading
import shutil
import time
from collections import deque
from pathlib import Path

from .analyze import SegmentAnalyzer
from .config import Config, Streamer
from .db import DB
from .money import CampaignStore, MoneyTracker, campaign_ctx, campaign_records, default_campaigns
from .notify import Notifier
from .platforms.base import LiveInfo
from .platforms.kick import Kick, KickChat
from .platforms.twitch import Twitch, TwitchChat
from .platforms.youtube import YouTube, YouTubeChat
from .poster import Poster
from .recorder import Recorder
from .render import render_clip

log = logging.getLogger("app")


def is_target_game(cfg: Config, info: LiveInfo) -> bool:
    gf = cfg["game_filter"]
    if not gf.get("enabled", True):
        return True  # dashboard switch: clip everything
    cats, rx = gf.get("categories") or [], gf.get("title_regex") or ""
    if not cats and not rx:
        return True  # clip everything
    cat = (info.category or "").lower()
    if cat:   # the platform's category is the truth; a title saying "GTA 6 tomorrow" doesn't make slots GTA 6
        return any(c.lower() in cat for c in cats)
    return bool(rx and re.search(rx, info.title or "", re.I))   # YouTube has no category, so use the title


class Session:
    def __init__(self, app: "App", streamer: Streamer, info: LiveInfo):
        self.app, self.s, self.info = app, streamer, info
        self.id = app.db.start_session(streamer.name, info.platform, info.stream_id, info.title, info.category)
        self.chat = deque(maxlen=200_000)
        self.chat_lock = threading.Lock()
        self.chat_thread = None
        self.recorder: Recorder | None = None
        self.clips_made = 0
        self.misses = 0
        self.was_target = False
        self.dir = app.cfg.data_dir / "segments" / f"{streamer.key}_{self.id}"
        self.started = time.time()
        if app.start_chat:
            self._start_chat()

    def on_msg(self, ts, user, text):
        with self.chat_lock:
            self.chat.append((ts, user, text))

    def chat_between(self, a, b):
        with self.chat_lock:
            return [m for m in self.chat if a <= m[0] <= b]

    def _start_chat(self):
        i, app = self.info, self.app
        try:
            if i.platform == "twitch":
                self.chat_thread = TwitchChat(i.handle, self.on_msg)
            elif i.platform == "kick":
                room = app.kick.chatroom_id(i.handle, self.s.kick_chatroom_id)
                self.chat_thread = KickChat(room, self.on_msg) if room else None
            elif i.platform == "youtube" and i.extra.get("live_chat_id"):
                self.chat_thread = YouTubeChat(app.cfg.env("YOUTUBE_API_KEY"), i.extra["live_chat_id"], self.on_msg)
            if self.chat_thread:
                self.chat_thread.start()
        except Exception as e:
            log.warning("chat start failed for %s: %s", self.s.name, e)

    def start_recording(self):
        if self.recorder and self.recorder.is_alive():
            return
        r = self.app.cfg["recorder"]
        self.recorder = Recorder(self.info.url, self.info.platform, self.dir, r["segment_seconds"], r["quality"],
                                 on_segment=lambda p, t: self.app.jobs.put((self, p, t)),
                                 twitch_disable_ads=r["twitch_disable_ads"],
                                 twitch_oauth=self.app.cfg.env("TWITCH_OAUTH_TOKEN"),
                                 source_cmd=self.app.source_cmd_for(self.info),
                                 min_segment_bytes=r.get("min_segment_bytes", 1_000_000),
                                 min_tail_bytes=r.get("min_tail_bytes", 5_000_000))
        self.recorder.start()
        log.info("recording %s → %s", self.s.name, self.dir)

    def stop_recording(self):
        if self.recorder:
            self.recorder.stop()

    def end(self):
        self.stop_recording()
        if self.chat_thread:
            self.chat_thread.stop()
        self.app.db.end_session(self.id)


class App:
    def __init__(self, cfg: Config | None = None, *, twitch=None, kick=None, youtube=None, notifier=None,
                 start_chat: bool = True):
        self.cfg = cfg or Config()
        self.db = DB(self.cfg.data_dir / "clipper.db")
        self.n = notifier or Notifier(self.cfg)
        e = self.cfg.env
        self.twitch = twitch or Twitch(e("TWITCH_CLIENT_ID"), e("TWITCH_CLIENT_SECRET"))
        self.kick = kick or Kick(e("KICK_CLIENT_ID"), e("KICK_CLIENT_SECRET"))
        self.yt = youtube or YouTube(e("YOUTUBE_API_KEY"))
        self.start_chat = start_chat
        self.sessions: dict[str, Session] = {}
        self.jobs: queue.Queue = queue.Queue()
        self.analyzer = SegmentAnalyzer(self.cfg)
        self.analyzer.notify = lambda m: self.n.error(m)
        self.poster: Poster | None = None
        self.campaigns = CampaignStore(self.cfg.data_dir / "campaigns.json", [s.name for s in self.cfg.streamers])
        self.money = MoneyTracker(self.cfg, self.db, self.n, lambda: self.poster)
        self.started_at = time.time()
        self.last_poll = 0.0
        self.poll_errors: dict[str, str] = {}
        self.processing: str = ""            # segment currently being analysed (for the dashboard)
        self.source_cmd_for = lambda info: None   # tests swap in a local-file source
        self._poll_now = threading.Event()
        closed = self.db.close_orphan_sessions()      # left open by the last crash/restart
        if closed:
            log.info("closed %d sessions left open by the last run", closed)
        if self.db.label_own_videos():
            log.info("labelled your earlier own videos as originals")

    # ── dashboard view of everything ──
    def snapshot(self) -> dict:
        streamers = []
        for s in self.cfg.streamers:
            sess = self.sessions.get(s.key)
            rec = bool(sess and sess.recorder and sess.recorder.is_alive())
            streamers.append({
                "name": s.name, "enabled": s.enabled,
                "handles": {k: v for k, v in (("twitch", s.twitch), ("kick", s.kick), ("youtube", s.youtube)) if v},
                "live": bool(sess), "platform": sess.info.platform if sess else "",
                "url": sess.info.url if sess else "", "title": sess.info.title if sess else "",
                "category": sess.info.category if sess else "", "viewers": sess.info.viewers if sess else 0,
                "is_gta": bool(sess and sess.was_target), "recording": rec,
                "clips_made": sess.clips_made if sess else 0,
                "chat_msgs": len(sess.chat) if sess else 0,
                "since": sess.started if sess else 0, "error": self.poll_errors.get(s.name, ""),
            })
        return {"streamers": streamers, "last_poll": self.last_poll, "started_at": self.started_at,
                "queue": self.jobs.qsize(), "processing": self.processing}

    def poll_now(self):
        self._poll_now.set()

    # ── monitor ──
    def poll(self):
        if self.cfg.reload_if_changed():
            log.info("settings changed on disk: applied")
        twitch_live = {}
        try:
            twitch_live = self.twitch.check_many([s.twitch for s in self.cfg.streamers if s.twitch])
        except Exception as ex:
            log.warning("twitch check failed: %s", ex)
        for s in self.cfg.streamers:
            if not s.enabled:
                if s.key in self.sessions:          # switched off in the dashboard mid-stream
                    self.sessions.pop(s.key).end()
                continue
            info = twitch_live.get(s.twitch.lower()) if s.twitch else None
            self.poll_errors.pop(s.name, None)
            for plat, fn, handle in (("kick", self.kick.check, s.kick), ("youtube", self.yt.check, s.youtube)):
                if info or not handle:
                    continue
                try:
                    info = fn(handle)
                except Exception as ex:
                    log.warning("%s check failed for %s: %s", plat, s.name, ex)
                    self.poll_errors[s.name] = f"{plat}: {ex}"[:200]
            self._update(s, info)
        self.last_poll = time.time()

    def _update(self, s: Streamer, info: LiveInfo | None):
        sess = self.sessions.get(s.key)
        mon = self.cfg["monitor"]
        if info and not sess:
            sess = self.sessions[s.key] = Session(self, s, info)
            target = self.should_record(s, info)
            log.info("%s LIVE on %s (%s) target=%s", s.name, info.platform, info.category or info.title, target)
            if mon["notify_on_any_live"] or target:
                self.n.went_live(s.name, info, target)
            sess.was_target = target
            if target:
                sess.start_recording()
        elif info and sess:
            sess.misses = 0
            self.db.touch_session(sess.id)
            target = self.should_record(s, info)
            if target and not sess.was_target:
                if mon["notify_on_game_switch"]:
                    self.n.switched_game(s.name, info)
                sess.start_recording()
            elif not target and sess.was_target:
                log.info("%s left GTA 6 / campaign content (%s) — pausing recorder", s.name, info.category)
                sess.stop_recording()
            sess.was_target, sess.info.title, sess.info.category = target, info.title, info.category
        elif not info and sess:
            sess.misses += 1
            if sess.misses >= 3:   # 3 misses in a row = really offline (APIs flap)
                log.info("%s offline", s.name)
                sess.end()
                self.n.went_offline(s.name, sess.clips_made)
                del self.sessions[s.key]

    def monitor_loop(self):
        while True:
            try:
                self.poll()
            except Exception as ex:
                log.exception("poll failed: %s", ex)
            self._poll_now.wait(self.cfg["monitor"]["poll_seconds"])
            self._poll_now.clear()

    # ── analysis + render ──
    def worker_loop(self):
        while True:
            sess, seg, seg_start = self.jobs.get()
            try:
                self.processing = f"{sess.s.name}: {seg.name}"
                self.process(sess, seg, seg_start)
            except Exception as ex:
                log.exception("segment failed %s: %s", seg, ex)
                self.n.error(f"Segment {seg.name} failed: {ex}")
            finally:
                self.processing = ""
                if not self.cfg["recorder"]["keep_raw_segments"]:
                    seg.unlink(missing_ok=True)

    def process(self, sess: Session, seg: Path, seg_start: float):
        t0 = time.time()
        chat = sess.chat_between(seg_start - 5, seg_start + self.cfg["recorder"]["segment_seconds"] + 30)
        gta = is_target_game(self.cfg, sess.info)
        camp = self.campaigns.live_for(sess.s.name, live_streams=True)
        ctx = {"streamer": sess.s.name, "title": sess.info.title,
               "game": "GTA 6 (Grand Theft Auto VI)" if gta else (sess.info.category or "whatever is on screen"),
               "campaign": campaign_ctx(camp)}
        picks = self.analyzer.analyze(seg, seg_start, chat, ctx)
        log.info("%s: %d picks in %.0fs (%d chat msgs)", seg.name, len(picks), time.time() - t0, len(chat))
        for p in picks:
            self.make_clip(sess.s, sess.id, sess.info.platform, seg, seg_start, p)
            sess.clips_made += 1

    def make_clip(self, streamer: Streamer, session_id, platform, src: Path, seg_start, p) -> dict:
        d = self.cfg.data_dir
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(seg_start + p["start"]))
        name = f"{streamer.key}_{stamp}"
        out, prev = d / "clips" / f"{name}.mp4", d / "previews" / f"{name}_preview.mp4"
        render_clip(src, p["start"], p["end"], p["words"], p["hook"], streamer, self.cfg["render"], out, prev,
                    d / "work")
        review = self.cfg["posting"]["mode"] == "review"
        cid = self.db.add_clip(session_id=session_id, streamer=streamer.name, platform=platform,
                               wall_start=seg_start + p["start"], duration=p["end"] - p["start"], file=str(out),
                               preview=str(prev), score=float(p.get("score", 0)), hook=p["hook"],
                               caption=p.get("caption", ""), hashtags=p.get("hashtags", []),
                               yt_title=p.get("yt_title", ""), reason=p.get("reason", ""),
                               status="pending_review" if review else "approved",
                               campaign=",".join(c["id"] for c in self.pick_campaigns(streamer.name, p,
                                                                                       vod=platform == "vod")))
        clip = self.db.clip(cid)
        camps = self.campaigns.for_row(clip)
        if camps:
            clip["campaign_hint"] = ", ".join(c["name"] for c in camps)
        msg_id = self.n.clip_ready(clip, prev, needs_review=review)
        if msg_id:
            self.db.set_clip(cid, discord_msg_id=str(msg_id))
        log.info("clip #%d ready: %s (score %.0f)", cid, p["hook"], clip["score"])
        return clip

    def pick_campaigns(self, streamer: str, pick: dict, vod: bool = False) -> list[dict]:
        """Campaigns this moment meets: Claude's say-so when it judged it, else single-streamer campaigns."""
        live = self.campaigns.live_for(streamer, live_streams=not vod)
        if vod and isinstance(pick.get("campaigns"), list):    # a channel's own name needn't be a streamer of ours
            live = [c for c in self.campaigns.all() if self.campaigns.is_live(c)]
        if isinstance(pick.get("campaigns"), list):
            said = {str(x) for x in pick["campaigns"]}
            return [c for c in live if c["id"] in said]
        return default_campaigns(live)

    def disk_too_low(self) -> bool:
        """Stop recording before the disk fills: a full disk breaks recordings, renders and the database."""
        free_gb = shutil.disk_usage(self.cfg.data_dir).free / 1e9
        low = free_gb < float(self.cfg["maintenance"].get("stop_recording_below_gb", 8))
        if low and time.time() - getattr(self, "_disk_warned", 0) > 3 * 3600:
            self._disk_warned = time.time()
            log.warning("only %.1f GB free: not recording until space is freed", free_gb)
            self.n.error(f"Only {free_gb:.1f} GB free on the Mac, so recording is paused. Free up space and it "
                         f"resumes on its own.")
        return low

    def should_record(self, s, info) -> bool:
        """GTA 6 as before, plus anything a live campaign for this streamer pays for (never gambling),
        and nothing while the disk is nearly full."""
        if self.disk_too_low():
            return False
        if is_target_game(self.cfg, info):
            return True
        return campaign_records(self.campaigns.live_for(s.name, live_streams=True), info.category or "",
                                info.title or "")

    def start_background(self, gui: bool = True, poster: bool = True, maintenance: bool = True,
                         money: bool = True):
        """Everything except the monitor loop (tests drive poll() themselves)."""
        from . import analyze as _an
        _an.USAGE_FILE = self.cfg.data_dir / "llm_usage.json"     # token spend + judged-segment log
        if poster:
            self.poster = Poster(self.cfg, self.db, self.n)
            self.poster.start()
            if money:
                self.money.start()
        from .jobs import JobManager
        from .watcher import ChannelWatcher
        self.job_manager = JobManager(self)          # shared with the dashboard, so its Tools list shows these
        if money and self.cfg.env("YOUTUBE_API_KEY"):
            self.watcher = ChannelWatcher(self, self.job_manager)
            self.watcher.start()
        threading.Thread(target=self.worker_loop, daemon=True, name="worker").start()
        if maintenance:
            from .maintenance import Maintenance
            Maintenance(self.cfg, self.db).start()
        if gui:
            from .gui import start_gui
            try:
                self.gui = start_gui(self)
            except OSError as e:          # port taken: keep clipping, say why the dashboard is missing
                log.error("dashboard could not start on port %s: %s", self.cfg.raw.get("gui", {}).get("port"), e)

    def run(self):
        log.info("GTA 6 clipper starting, watching %s", ", ".join(s.name for s in self.cfg.streamers))
        self.start_background()
        self.monitor_loop()
