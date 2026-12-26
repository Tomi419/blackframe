"""Results: post views, followers, and progress toward each platform's own payout programme.

MoneyTracker reads each account's post views from Post for Me's account feed every few hours, works out how
close each account is to TikTok Creator Rewards, the YouTube Partner Programme and X's rewards, and pings Discord
once when one qualifies.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import time
from pathlib import Path

import requests

from .db import HUB_KINDS
from .posts import PLATFORMS

log = logging.getLogger("money")


# ───────────────────────── platform programmes ─────────────────────────
def youtube_views_needed(today: dt.date | None = None) -> int:
    """New Shorts applicants need 10M views in 90 days, rising to 20M from 1 February 2027."""
    today = today or dt.date.today()
    return 20_000_000 if today >= dt.date(2027, 2, 1) else 10_000_000


def programmes(today: dt.date | None = None) -> dict:
    return {
        "tiktok": {"programme": "Creator Rewards", "followers": 10_000, "views": 100_000, "days": 30,
                   "followers_label": "followers", "views_label": "views in the last 30 days",
                   "note": "Pays only on videos of 1 minute or longer that TikTok counts as original."},
        "youtube": {"programme": "Partner Programme (Shorts)", "followers": 1_000,
                    "views": youtube_views_needed(today), "days": 90,
                    "followers_label": "subscribers", "views_label": "Shorts views in the last 90 days",
                    "note": "YouTube reviews the channel by hand and rejects channels of unedited reposted "
                            "clips. Original posts and real editing are what get it through."},
        "x": {"programme": "Original Content Rewards", "followers": 500, "views": 500_000, "days": 90,
              "followers_label": "verified followers", "views_label": "Home Timeline impressions in 90 days",
              "note": "Needs X Premium, and only counts verified followers and impressions from Premium users. "
                      "The numbers here count everyone, so treat them as a ceiling."},
        "instagram": {"programme": None, "followers": 0, "views": 0, "days": 30,
                      "followers_label": "followers", "views_label": "views in the last 30 days",
                      "note": "Instagram has no open per-view payout in the UK. It earns through "
                              "brand deals."},
    }


def progress(platform: str, followers: int | None, views: int | None, today: dt.date | None = None) -> dict:
    p = programmes(today)[platform]
    out = {"platform": platform, **p, "followers_now": followers, "views_now": views}
    if not p["programme"]:
        out.update(eligible=False, followers_pct=None, views_pct=None)
        return out
    fp = None if followers is None else min(100.0, 100.0 * followers / p["followers"])
    vp = None if views is None else min(100.0, 100.0 * views / p["views"])
    out.update(followers_pct=fp, views_pct=vp,
               eligible=bool(followers is not None and views is not None
                             and followers >= p["followers"] and views >= p["views"]))
    return out


# ───────────────────────── feed parsing (Post for Me account feed) ─────────────────────────
VIEW_KEYS = ("views", "view_count", "video_views", "video_view_count", "play_count", "plays",
             "impressions", "impression_count", "reach")
LIKE_KEYS = ("likes", "like_count", "favorite_count", "digg_count")
COMMENT_KEYS = ("comments", "comment_count", "reply_count")
SHARE_KEYS = ("shares", "share_count", "retweet_count", "reposts")
TIME_KEYS = ("posted_at", "published_at", "created_at", "timestamp", "create_time", "date")
URL_KEYS = ("platform_url", "url", "permalink", "share_url", "link")


def _num(d: dict, keys) -> int | None:
    for k in keys:
        v = d.get(k)
        if isinstance(v, dict):                    # e.g. {"views": {"value": 12}}
            v = v.get("value", v.get("count"))
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(v)
        if isinstance(v, str) and v.strip().isdigit():
            return int(v)
    return None


def item_metrics(item: dict) -> dict:
    """Views/likes/comments/shares from one feed item, whatever each platform calls them."""
    m = item.get("metrics") or {}
    if isinstance(m, list):                         # [{"name": "views", "value": 3}, …]
        m = {x.get("name") or x.get("key"): x.get("value") for x in m if isinstance(x, dict)}
    flat = {**{k: v for k, v in item.items() if not isinstance(v, (dict, list))}, **m}
    return {"views": _num(flat, VIEW_KEYS), "likes": _num(flat, LIKE_KEYS),
            "comments": _num(flat, COMMENT_KEYS), "shares": _num(flat, SHARE_KEYS)}


def item_time(item: dict) -> float | None:
    for k in TIME_KEYS:
        v = item.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return float(v) / (1000 if v > 1e12 else 1)
        if isinstance(v, str) and v:
            try:
                return dt.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
    return None


def item_url(item: dict) -> str:
    for k in URL_KEYS:
        if isinstance(item.get(k), str) and item[k].startswith("http"):
            return item[k]
    return ""


def post_key(url: str) -> str:
    """The platform's own post id from a link, so feed items match the links we stored."""
    m = re.search(r"(?:video|reel|reels|p|status|shorts)/([\w\-]+)", url or "") or \
        re.search(r"[?&]v=([\w\-]+)", url or "")
    return m.group(1) if m else ""


# ───────────────────────── tracker ─────────────────────────
class MoneyTracker(threading.Thread):
    """Every few hours: pull post views per account, work out progress, flag programmes you now qualify for."""

    def __init__(self, cfg, db, notifier, poster_ref):
        super().__init__(daemon=True, name="money")
        self.cfg, self.db, self.n, self.poster_ref = cfg, db, notifier, poster_ref
        self.path = cfg.data_dir / "money.json"
        self.manual_path = cfg.data_dir / "money_manual.json"
        self.stop_evt, self.kick = threading.Event(), threading.Event()
        self.lock = threading.Lock()

    # persisted state
    def state(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return {"accounts": {}, "alerted": [], "refreshed_at": 0}

    def _save(self, st):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=2))
        tmp.replace(self.path)

    def manual(self) -> dict:
        try:
            return json.loads(self.manual_path.read_text())
        except Exception:
            return {}

    def set_followers(self, changes: dict) -> dict:
        m = self.manual()
        for plat, v in changes.items():
            if plat not in PLATFORMS:
                raise ValueError(f"unknown platform {plat}")
            if v in ("", None):
                m.pop(plat, None)
                continue
            n = int(float(str(v).replace(",", "")))
            if n < 0:
                raise ValueError("followers can't be negative")
            m[plat] = {"followers": n, "at": time.time()}
        self.manual_path.write_text(json.dumps(m, indent=2))
        self.check_eligibility()
        return m

    # data sources
    def _feed(self, api, account_id, since: float) -> tuple[list[dict], str]:
        items, cursor = [], None
        for _ in range(10):                          # up to ~500 recent posts per account
            try:
                page = api.feed(account_id, cursor=cursor)
            except Exception as e:
                msg = str(e)
                if any(c in msg for c in ("401", "403", "404")):
                    return items, "no feed access: reconnect this account in Post for Me with feed access"
                return items, msg[:200]
            data = page.get("data", []) if isinstance(page, dict) else page
            items += data
            cursor = (page.get("meta") or {}).get("next_cursor") or page.get("next_cursor") \
                if isinstance(page, dict) else None
            oldest = min((t for t in (item_time(i) for i in data) if t), default=None)
            if not cursor or not data or (oldest and oldest < since):
                break
        return items, ""

    def _youtube_subs(self, account: dict) -> int | None:
        key = self.cfg.env("YOUTUBE_API_KEY")
        if not key:
            return None
        cid = str(account.get("user_id") or account.get("platform_user_id") or "")
        params = {"part": "statistics", "key": key}
        if cid.startswith("UC"):
            params["id"] = cid
        else:
            params["forHandle"] = "@" + str(account.get("username", "")).lstrip("@")
        try:
            r = requests.get("https://www.googleapis.com/youtube/v3/channels", params=params, timeout=20)
            r.raise_for_status()
            items = r.json().get("items") or []
            stats = items[0]["statistics"] if items else {}
            return None if stats.get("hiddenSubscriberCount") else int(stats.get("subscriberCount", 0))
        except Exception as e:
            log.info("youtube subscriber count unavailable: %s", e)
            return None

    @staticmethod
    def _followers_from_account(a: dict) -> int | None:
        for src in (a, a.get("metadata") or {}, a.get("platform_data") or {}):
            n = _num(src, ("follower_count", "followers_count", "followers", "subscriber_count"))
            if n is not None:
                return n
        return None

    def refresh(self) -> dict:
        with self.lock:
            poster = self.poster_ref()
            st = self.state()
            if not poster:
                return st
            now = time.time()
            progs = programmes()
            accounts = {}
            for plat, accs in poster.accounts.items():
                for a in accs:
                    raw = poster.raw_accounts.get(a["id"], a)
                    days = progs[plat]["days"]
                    items, err = self._feed(poster.api, a["id"], now - 90 * 86400)
                    views_window = posts_window = 0
                    for it in items:
                        t, m = item_time(it), item_metrics(it)
                        if t and t >= now - days * 86400 and m["views"] is not None:
                            views_window += m["views"]
                            posts_window += 1
                        self._store_post_views(a["id"], it, m)
                    followers = self._followers_from_account(raw)
                    if plat == "youtube" and followers is None:
                        followers = self._youtube_subs(raw)
                    accounts[a["id"]] = {"platform": plat, "username": a["username"], "followers": followers,
                                         "views_window": views_window if items else None,
                                         "posts_counted": posts_window, "feed_items": len(items),
                                         "error": err, "fetched_at": now}
            st.update(accounts=accounts, refreshed_at=now)
            self._save(st)
        self.check_eligibility()
        try:
            self.reach_check()
        except Exception as e:
            log.warning("reach check failed: %s", e)
        return st

    def _store_post_views(self, account_id, item, m):
        if m["views"] is None:
            return
        url = item_url(item)
        key = post_key(url)
        pfm_id = item.get("social_post_id") or item.get("post_id") or ""
        rows = self.db.all("SELECT id, url, pfm_post_id, posted_at FROM posts WHERE account_id=? AND ok=1",
                           (account_id,))
        for p in rows:
            if (url and p["url"] == url) or (key and post_key(p["url"] or "") == key) or \
                    (pfm_id and p["pfm_post_id"] == pfm_id):
                self.db.q("UPDATE posts SET views=?, views_at=? WHERE id=?", (m["views"], time.time(), p["id"]))
                return
        # TikTok gives back only the profile link when posting: match by time instead, when it's unambiguous
        t = item_time(item)
        if not t:
            return
        near = [p for p in rows if abs((p["posted_at"] or 0) - t) < 900 and
                (not p["url"] or re.search(r"tiktok\.com/@[^/?#]+/?$", p["url"]))]
        if len(near) == 1:
            self.db.q("UPDATE posts SET views=?, views_at=?, url=? WHERE id=?",
                      (m["views"], time.time(), url or near[0]["url"], near[0]["id"]))

    def reach_check(self):
        """Spot a platform quietly stopping showing the posts (a shadowban or reach restriction): the last few
        posts, each at least a day old, getting almost nothing while earlier ones did fine. Warns once in
        Discord with where to check; it doesn't change posting by itself."""
        st = self.state()
        sent = st.setdefault("reach_alerts", {})
        now = time.time()
        for plat in PLATFORMS:
            rows = self.db.all("SELECT p.clip_id, p.views FROM posts p JOIN clips c ON c.id=p.clip_id WHERE "
                               f"c.kind IN {HUB_KINDS} AND p.platform=? AND p.ok=1 AND p.views IS NOT NULL "
                               "AND p.posted_at<? ORDER BY p.posted_at", (plat, now - 86400))
            if len(rows) < 8:
                continue
            recent, earlier = [r["views"] for r in rows[-4:]], sorted(r["views"] for r in rows[:-4])
            usual = earlier[len(earlier) // 2]
            if usual >= 200 and max(recent) < 0.05 * usual and now - sent.get(plat, 0) > 3 * 86400:
                sent[plat] = now
                where = {"tiktok": "TikTok app → Settings → Account → Account status",
                         "instagram": "Instagram → Settings → Account status (and Professional dashboard)",
                         "youtube": "YouTube Studio → Content and the email for any strikes or limits",
                         "x": "X → Settings → Your account / any notices"}.get(plat, plat)
                self.n.error(f"⚠️ {plat}: the last 4 posts got {', '.join(map(str, recent))} views after a day, "
                             f"against the usual ~{usual}. That looks like reduced reach. Check {where} for a "
                             f"warning or restriction.")
                log.warning("possible reach restriction on %s: recent %s vs usual %s", plat, recent, usual)
        self._save(st)

    # summaries
    def platform_rows(self) -> list[dict]:
        st, man = self.state(), self.manual()
        rows = []
        for plat in PLATFORMS:
            accs = [v for v in st.get("accounts", {}).values() if v["platform"] == plat]
            auto = next((a["followers"] for a in accs if a.get("followers") is not None), None)
            followers = auto if auto is not None else (man.get(plat) or {}).get("followers")
            views = sum(a["views_window"] for a in accs if a.get("views_window") is not None) \
                if any(a.get("views_window") is not None for a in accs) else None
            row = progress(plat, followers, views)
            row.update(accounts=[a["username"] for a in accs], followers_source="auto" if auto is not None
                       else ("you" if plat in man else None),
                       error="; ".join(sorted({a["error"] for a in accs if a.get("error")})))
            rows.append(row)
        return rows

    def check_eligibility(self):
        st = self.state()
        alerted = set(st.get("alerted", []))
        for row in self.platform_rows():
            key = f"{row['platform']}:{row['views']}"     # re-alert if the bar itself changes (YouTube, Feb 2027)
            if row["eligible"] and key not in alerted:
                self.n.eligible(row)
                alerted.add(key)
        st["alerted"] = sorted(alerted)
        self._save(st)

    def run(self):
        hours = float(self.cfg.raw.get("results", {}).get("refresh_hours", 6))
        self.stop_evt.wait(120)                      # let the poster load accounts first
        while not self.stop_evt.is_set():
            try:
                self.refresh()
            except Exception as e:
                log.exception("money refresh failed: %s", e)
            self.kick.wait(hours * 3600)
            self.kick.clear()

    def refresh_soon(self):
        self.kick.set()

    def stop(self):
        self.stop_evt.set()
        self.kick.set()


def top_posts(db, days: int = 30, limit: int = 10) -> list[dict]:
    """The hub's best posts by views across every platform."""
    return db.all("SELECT c.id, c.hook, c.yt_title, c.caption, c.posted_at, SUM(p.views) views, "
                  "GROUP_CONCAT(p.platform || ':' || COALESCE(p.views, 0)) split FROM clips c JOIN posts p ON "
                  f"p.clip_id=c.id WHERE c.kind IN {HUB_KINDS} AND p.ok=1 AND p.views IS NOT NULL AND c.posted_at>? "
                  "GROUP BY c.id ORDER BY views DESC LIMIT ?", (time.time() - days * 86400, limit))


def best_hours(db, days: int = 90, least: int = 12) -> list[dict]:
    """Average views by the hour a post went out, once there are enough posts for it to mean something."""
    rows = db.all(f"SELECT p.posted_at, p.views FROM posts p JOIN clips c ON c.id=p.clip_id WHERE c.kind IN "
                  f"{HUB_KINDS} AND p.ok=1 AND p.views IS NOT NULL AND p.posted_at BETWEEN ? AND ?",
                  (time.time() - days * 86400, time.time() - 86400))
    if len(rows) < least:
        return []
    by: dict[int, list] = {}
    for r in rows:
        by.setdefault(time.localtime(r["posted_at"]).tm_hour, []).append(r["views"])
    out = [{"hour": h, "avg": round(sum(v) / len(v)), "posts": len(v)} for h, v in by.items() if len(v) >= 3]
    return sorted(out, key=lambda r: -r["avg"])[:3]
