"""Tiny SQLite store for posts (thread-safe via a lock).

`clips` holds one row per post, `posts` one row per platform it went to. The table names, and the rows from
when Blackframe clipped live streams, are kept as they were."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY, streamer TEXT, platform TEXT, stream_id TEXT,
  title TEXT, category TEXT, started_at REAL, ended_at REAL);
CREATE TABLE IF NOT EXISTS clips(
  id INTEGER PRIMARY KEY, session_id INTEGER, streamer TEXT, platform TEXT,
  wall_start REAL, duration REAL, file TEXT, preview TEXT, score REAL,
  hook TEXT, caption TEXT, hashtags TEXT, yt_title TEXT, reason TEXT,
  status TEXT, created_at REAL, posted_at REAL, pfm_post_id TEXT,
  results TEXT, discord_msg_id TEXT);
CREATE TABLE IF NOT EXISTS posts(
  id INTEGER PRIMARY KEY, clip_id INTEGER, account_id TEXT, platform TEXT,
  posted_at REAL, url TEXT, ok INTEGER, error TEXT);
"""
# Columns added after the first release: (table, column, type). Added in place on start-up.
MIGRATIONS = [("clips", "kind", "TEXT DEFAULT 'clip'"),        # see HUB_KINDS below
              ("clips", "campaign", "TEXT"),                    # campaign id the clip was posted for
              ("posts", "campaign", "TEXT"),
              ("posts", "pfm_post_id", "TEXT"),
              ("posts", "submitted_at", "REAL"),                # when you submitted the link to the campaign
              ("posts", "views", "INTEGER"),
              ("posts", "views_at", "REAL"),
              ("sessions", "last_seen", "REAL"),
              # posts made in the hub
              ("clips", "media", "TEXT"),                       # JSON [{file, kind, duration, width, height}]
              ("clips", "platforms", "TEXT"),                   # JSON list; empty = every platform
              ("clips", "scheduled_at", "REAL"),                # exact time; empty = next free queue slot
              ("clips", "options", "TEXT")]                     # JSON: ai, paid, story, captions per platform
# clip kind: post (made in Create) | cut (a clip from your long video) | clip, original (from before the hub)
HUB_KINDS = "('post','cut')"
# clip status: pending_review | approved | rejected | posting | posted | failed | expired


class DB:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            for table, col, typ in MIGRATIONS:
                have = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
                if col not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            self.conn.commit()

    def q(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur

    def all(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # sessions
    def start_session(self, streamer, platform, stream_id, title, category) -> int:
        return self.q("INSERT INTO sessions(streamer,platform,stream_id,title,category,started_at) "
                      "VALUES(?,?,?,?,?,?)",
                      (streamer, platform, stream_id, title, category, time.time())).lastrowid

    def end_session(self, sid):
        self.q("UPDATE sessions SET ended_at=? WHERE id=?", (time.time(), sid))

    # clips
    def add_clip(self, **c) -> int:
        c.setdefault("created_at", time.time())
        for k in ("hashtags", "media", "platforms", "options"):
            if isinstance(c.get(k), (list, dict)):
                c[k] = json.dumps(c[k])
        cols = ",".join(c)
        return self.q(f"INSERT INTO clips({cols}) VALUES({','.join('?' * len(c))})",
                      tuple(c.values())).lastrowid

    def set_clip(self, cid, **fields):
        for k in ("hashtags", "media", "platforms", "options"):
            if isinstance(fields.get(k), (list, dict)):
                fields[k] = json.dumps(fields[k])
        sets = ",".join(f"{k}=?" for k in fields)
        self.q(f"UPDATE clips SET {sets} WHERE id=?", (*fields.values(), cid))

    def clip(self, cid):
        r = self.all("SELECT * FROM clips WHERE id=?", (cid,))
        return r[0] if r else None

    # posts
    def log_post(self, clip_id, account_id, platform, url, ok, error="", campaign=None, pfm_post_id=None):
        self.q("INSERT INTO posts(clip_id,account_id,platform,posted_at,url,ok,error,campaign,pfm_post_id) "
               "VALUES(?,?,?,?,?,?,?,?,?)", (clip_id, account_id, platform, time.time(), url, int(ok), error,
                                            campaign, pfm_post_id))

    def posts_last_24h(self, account_id) -> int:
        return self.all("SELECT COUNT(*) n FROM posts WHERE account_id=? AND ok=1 AND posted_at>?",
                        (account_id, time.time() - 86400))[0]["n"]

    def last_post_time(self, account_id) -> float:
        r = self.all("SELECT MAX(posted_at) t FROM posts WHERE account_id=? AND ok=1", (account_id,))
        return r[0]["t"] or 0.0
