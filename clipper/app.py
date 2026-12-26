"""Starts everything: the poster (schedule + queue), results tracking, background jobs and the dashboard."""
from __future__ import annotations

import json
import logging
import threading
import time

from . import analyze
from .config import Config
from .db import DB
from .money import MoneyTracker
from .notify import Notifier
from .poster import Poster

log = logging.getLogger("app")
EDITABLE = "('pending_review','approved','rejected','expired','failed')"


class App:
    def __init__(self, cfg: Config | None = None, *, notifier=None):
        self.cfg = cfg or Config()
        self.db = DB(self.cfg.data_dir / "clipper.db")
        self.n = notifier or Notifier(self.cfg)
        self.analyzer = analyze.SegmentAnalyzer(self.cfg)
        self.analyzer.notify = lambda m: self.n.error(m)
        analyze.USAGE_FILE = self.cfg.data_dir / "llm_usage.json"     # AI spend per day
        self.poster: Poster | None = None
        self.money = MoneyTracker(self.cfg, self.db, self.n, lambda: self.poster)
        self.started_at = time.time()
        self.stop_evt = threading.Event()
        from .jobs import JobManager
        self.job_manager = JobManager(self)
        from .studio import Studio
        self.studio = Studio(self)

    def save_post(self, fields: dict) -> int:
        """Create a post, or update one that hasn't gone out yet (fields["id"])."""
        fields = {**fields}
        cid = fields.pop("id", None)
        if not cid:
            return self.db.add_clip(streamer="Blackframe", platform="post", kind="post", score=0, **fields)
        fields.setdefault("created_at", time.time())
        for k in ("media", "platforms", "options", "hashtags"):
            fields[k] = json.dumps(fields[k])
        sets = ",".join(f"{k}=?" for k in fields)
        # one statement, so an edit can never land on a post that has just started going out
        done = self.db.q(f"UPDATE clips SET {sets} WHERE id=? AND status IN {EDITABLE}", (*fields.values(), cid))
        if not done.rowcount:
            raise ValueError(f"#{cid} has already gone out, so it can't be changed")
        return cid

    def start_background(self, gui: bool = True, poster: bool = True, maintenance: bool = True, money: bool = True):
        if poster:
            self.poster = Poster(self.cfg, self.db, self.n)
            self.poster.start()
            if money:
                self.money.start()
        if maintenance:
            from .maintenance import Maintenance
            Maintenance(self.cfg, self.db).start()
        if gui:
            from .gui import start_gui
            try:
                self.gui = start_gui(self)
            except OSError as e:          # port taken: keep posting, say why the dashboard is missing
                log.error("dashboard could not start on port %s: %s", self.cfg.raw.get("gui", {}).get("port"), e)

    def run(self):
        log.info("Blackframe starting: queue slots %s", ", ".join(self.cfg["posting"]["slots"]))
        self.start_background()
        while not self.stop_evt.wait(30):
            if self.cfg.reload_if_changed():
                log.info("settings changed on disk: applied")
