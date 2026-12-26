"""Sends posts to TikTok, Instagram, YouTube and X through Post for Me.

A post goes out in one of two ways: at the exact time you picked, or from the queue, one at each posting time in
Settings, first in first out. When a platform can't take a post yet (its limit is reached, or the post failed),
the post goes everywhere else and that platform catches up by itself.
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

from .posts import NAMES, account_config, media_missing, media_of, options_of, platforms_of, problem, title_of
from .render import upload_copy, upload_image

log = logging.getLogger("poster")
BASE = "https://api.postforme.dev/v1"
NET_ERRORS = (requests.ConnectionError, requests.Timeout)


class UploadNetworkError(RuntimeError):
    """The video never reached Post for Me (network down or a 5xx from Post for Me): safe to try again,
    nothing was posted."""


class PostForMe:
    def __init__(self, api_key: str):
        self.h = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    def accounts(self, platform: str | None = None) -> list[dict]:
        params = {"platform": platform} if platform else {}
        r = requests.get(f"{BASE}/social-accounts", headers=self.h, params=params, timeout=30)
        r.raise_for_status()
        j = r.json()
        return j.get("data", j if isinstance(j, list) else [])

    def upload(self, file: Path, tries: int = 3, wait_s: float = 20) -> str:
        """Upload one video or photo. Network errors are retried here (an upload posts nothing, so retrying is safe)."""
        ctype = "image/jpeg" if file.suffix.lower() in (".jpg", ".jpeg") else "video/mp4"
        for attempt in range(1, tries + 1):
            try:
                r = requests.post(f"{BASE}/media/create-upload-url", headers=self.h, json={}, timeout=30)
                r.raise_for_status()
                j = r.json()
                with file.open("rb") as f:
                    put = requests.put(j["upload_url"], data=f, headers={"Content-Type": ctype}, timeout=600)
                put.raise_for_status()
                return j["media_url"]
            except (*NET_ERRORS, requests.HTTPError) as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if isinstance(e, requests.HTTPError) and not (status and status >= 500):
                    raise                                # 4xx: a real problem with the request, don't retry
                if attempt == tries:
                    raise UploadNetworkError(f"upload failed {tries} times, network: {e}") from e
                log.warning("upload to Post for Me failed (%s), retrying in %.0fs", type(e).__name__, wait_s)
                time.sleep(wait_s)
                wait_s *= 3

    def create_post(self, caption, media_urls, account_ids, account_configs, external_id) -> str:
        body = {"caption": caption.strip(), "social_accounts": account_ids, "media": [{"url": u} for u in media_urls],
                "account_configurations": account_configs, "external_id": external_id}
        r = requests.post(f"{BASE}/social-posts", headers=self.h, json=body, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"Post for Me {r.status_code}: {r.text[:500]}")
        return r.json()["id"]

    def feed(self, account_id: str, cursor: str | None = None, limit: int = 50) -> dict:
        """The account's posts with lifetime metrics (needs the account connected with feed access)."""
        params = {"expand": "metrics", "limit": limit}
        if cursor:
            params["cursor"] = cursor
        r = requests.get(f"{BASE}/social-account-feeds/{account_id}", headers=self.h, params=params, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"Post for Me {r.status_code}: {r.text[:200]}")
        return r.json()

    def auth_url(self, platform: str) -> str:
        """A link to (re)connect an account with posting AND feed access, so its view counts can be read."""
        body = {"platform": platform, "permissions": ["posts", "feeds"]}
        # some platforms can be linked in two ways, and which one works depends on how the Post for Me project is
        # set up: ask without choosing, and only if it insists, offer each in turn
        for kind in ("", *{"x": ("oauth2", "oauth1"), "instagram": ("instagram", "facebook")}.get(platform, ())):
            if kind:
                body["platform_data"] = {platform: {"connection_type": kind}}
            r = requests.post(f"{BASE}/social-accounts/auth-url", headers=self.h, json=body, timeout=30)
            if r.status_code < 400 or (not kind and "connection_type" not in r.text):
                break
        if r.status_code >= 400:
            raise RuntimeError(f"Post for Me {r.status_code}: {r.text[:200]}")
        j = r.json()
        url = j.get("url") or j.get("auth_url") or (j.get("data") or {}).get("url", "")
        if not url:
            raise RuntimeError(f"Post for Me returned no link: {str(j)[:200]}")
        return url

    def results(self, post_id: str) -> list[dict]:
        r = requests.get(f"{BASE}/social-post-results", headers=self.h, params={"post_id": post_id}, timeout=30)
        r.raise_for_status()
        j = r.json()
        return j.get("data", j if isinstance(j, list) else [])


SECRET_KEYS = {"access_token", "refresh_token", "token", "authorization", "client_secret", "api_key"}


def _scrub(o):
    if isinstance(o, dict):
        return {k: ("<hidden>" if k.lower() in SECRET_KEYS else _scrub(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [_scrub(x) for x in o]
    return o


def result_error(r: dict) -> str:
    """The most useful error text in one Post for Me result: its own, or the platform's from the last request."""
    msgs = [str(r.get("error") or "")]
    for req in ((r.get("details") or {}).get("requests") or [])[::-1]:
        for v in req.values():
            if isinstance(v, dict):
                for k in ("error", "message", "error_message", "description", "response"):
                    if v.get(k):
                        msgs.append(str(v[k]))
    return " | ".join(m for m in msgs if m)[:600]


def summarise_results(results: list[dict]) -> list[dict]:
    """What to keep of each result: who, whether it worked, the link and the reason. Never login tokens."""
    out = []
    for r in results:
        out.append({"social_account_id": r.get("social_account_id"), "success": r.get("success"),
                    "url": (r.get("platform_data") or {}).get("url", ""), "error": result_error(r),
                    "last_requests": _scrub(((r.get("details") or {}).get("requests") or [])[-3:])})
    return out


TIKTOK_PROFILE = re.compile(r"tiktok\.com/@[^/?#]+/?$")
LATE_H = 12            # a scheduled post this late (Mac off, key rejected) goes back to Drafts instead of out
SLOT_GRACE_H = 3       # a queue slot missed by less than this still goes out


def slot_times(slots: list[str], start: float, days: int = 21) -> list[float]:
    """Every queue slot after `start`, as timestamps in this Mac's own time zone."""
    day = dt.datetime.fromtimestamp(start).date()
    out = []
    for d in range(days + 1):
        for hhmm in slots:
            h, m = map(int, hhmm.split(":"))
            out.append(dt.datetime.combine(day + dt.timedelta(days=d), dt.time(h, m)).timestamp())
    return sorted(t for t in set(out) if t > start)


class Poster(threading.Thread):
    def __init__(self, cfg, db, notifier):
        super().__init__(daemon=True, name="poster")
        self.cfg, self.db, self.n = cfg, db, notifier
        self.api = PostForMe(cfg.env("POST_FOR_ME_API_KEY"))
        self.accounts: dict[str, list[dict]] = {}   # platform -> [{id, username}]
        self.raw_accounts: dict[str, dict] = {}     # id -> what Post for Me returned (for follower counts)
        self.account_error = ""                     # why accounts couldn't be read, for the dashboard
        self._accounts_at = 0.0
        self.stop_evt = threading.Event()
        self.lock = threading.RLock()               # the dashboard's "send again" and the loop never overlap
        self.result_poll_s, self.result_polls = 30.0, 40   # ~20 min for TikTok/YouTube processing
        self.tiktok_link_tries = 6                          # ~3 min to find a new TikTok in the feed
        self.tick_s = 20.0

    def ensure_accounts(self, force: bool = False):
        """Read the connected accounts: every 6 hours, or every 10 minutes while there are none."""
        every = 6 * 3600 if any(self.accounts.values()) and not self.account_error else 600
        if not force and time.time() - self._accounts_at < every:
            return
        self._accounts_at = time.time()
        try:
            self.load_accounts()
            err = "" if any(self.accounts.values()) else "No accounts are connected in Post for Me."
        except Exception as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            err = ("Post for Me rejected the API key, so nothing can post. Paste a new key in Settings."
                   if code in (401, 403) else f"Post for Me can't be reached ({type(e).__name__}).")
            if code in (401, 403):
                self.accounts = {}
            log.error("accounts could not be read: %s", e)
        if err and err != self.account_error:
            self.n.error(err)
        self.account_error = err

    def use_key(self, key: str):
        self.api = PostForMe(key)
        self.ensure_accounts(force=True)

    def load_accounts(self):
        for plat in self.p["platforms"]:
            ids = self.p["account_ids"].get(plat) or []
            if ids:
                self.accounts[plat] = [{"id": i, "username": i} for i in ids]
                continue
            accs = [a for a in self.api.accounts(plat) if a.get("status", "connected") == "connected"
                    and a.get("platform") == plat]
            self.raw_accounts.update({a["id"]: a for a in accs})
            self.accounts[plat] = [{"id": a["id"], "username": a.get("username", a["id"])} for a in accs]
        log.info("posting accounts: %s", {k: [a["username"] for a in v] for k, v in self.accounts.items()})

    @property
    def p(self):
        return self.cfg["posting"]          # read live, so changed settings apply straight away

    def _account_config(self, plat, acc_id, clip):
        return {"social_account_id": acc_id, "configuration":
                account_config(plat, clip, self.p.get(plat), self.p.get("default_hashtags") or "")}

    def can_take(self, plat: str, clip: dict) -> bool:
        """This post is meant for this platform, and the platform accepts its media."""
        return plat in platforms_of(clip) and not problem(
            plat, media_of(clip), clip.get("caption") or "", float(self.p.get("x_max_seconds", 140)),
            bool(options_of(clip).get("story")))

    def recover(self):
        """After a restart: finish what the last run was in the middle of.
        - posts sent to Post for Me whose links were never collected get collected now;
        - a clip left 'posting' goes back in the queue if nothing was sent, else counts as posted."""
        since = time.time() - 24 * 3600
        for clip in self.db.all("SELECT * FROM clips WHERE status='posting'"):
            sent = self.db.all("SELECT 1 FROM posts WHERE clip_id=? AND ok=1", (clip["id"],))
            self.db.set_clip(clip["id"], status="posted" if sent else "approved")
            log.info("post %s was mid-way at restart: now %s", clip["id"], "posted" if sent else "queued again")
        rows = self.db.all("SELECT * FROM posts WHERE error='pending' AND pfm_post_id IS NOT NULL "
                           "AND pfm_post_id!='' AND posted_at>?", (since,))
        groups: dict[tuple, list] = {}
        for r in rows:
            groups.setdefault((r["clip_id"], r["pfm_post_id"]), []).append(r)
        by_id = {a["id"]: (p, a) for p, accs in self.accounts.items() for a in accs}
        for (cid, pid), rs in groups.items():
            clip = self.db.clip(cid)
            targets = [by_id[r["account_id"]] for r in rs if r["account_id"] in by_id]
            if not clip or not targets:
                continue
            log.info("collecting links for post %s (%s) after restart", cid, pid)
            threading.Thread(target=self._collect, args=(clip, pid, targets), daemon=True).start()

    def run(self):
        self.ensure_accounts()
        try:
            self.recover()
        except Exception as e:
            log.exception("recovery after restart failed: %s", e)
        while not self.stop_evt.is_set():
            try:
                with self.lock:
                    self.tick()
            except Exception as e:
                log.exception("poster tick failed: %s", e)
            self.stop_evt.wait(self.tick_s)

    def check_reviews(self):
        for c in self.db.all("SELECT * FROM clips WHERE status='pending_review' AND discord_msg_id IS NOT NULL "
                             "AND discord_msg_id != ''"):
            verdict = self.n.review_decision(c["discord_msg_id"])
            if verdict:
                self.db.set_clip(c["id"], status=verdict, **({"created_at": time.time()} if verdict == "approved" else {}))
                text = (f"✅ Draft #{c['id']} added to the queue." if verdict == "approved"
                        else f"🗑️ Draft #{c['id']} binned.")
                self.n.ack(c["discord_msg_id"], text)

    def tick(self):
        self.ensure_accounts()
        self._take_repost_requests()
        self.check_reviews()
        if not any(self.accounts.values()):
            return
        behind = {plat for plat in list(self.accounts) if self._catch_up(plat)}
        self._post_due()
        self._post_from_queue(behind)

    def available(self, clip: dict, skip=()) -> list[tuple]:
        """The accounts this post can go to right now."""
        return [(plat, a) for plat, accs in self.accounts.items() if plat not in skip and self.can_take(plat, clip)
                and time.time() >= self.paused_until(plat)
                for a in accs if self.db.posts_last_24h(a["id"]) < self.daily_limit(plat)]

    def _back_to_drafts(self, clip: dict, why: str):
        self.db.set_clip(clip["id"], status="pending_review", scheduled_at=None, reason=why)
        self.n.error(f"#{clip['id']} {title_of(clip)}: {why}")

    def _post_due(self):
        """Posts with an exact time that has come. You picked the time, so only the platforms' limits apply."""
        now = time.time()
        for clip in self.db.all("SELECT * FROM clips WHERE status='approved' AND scheduled_at IS NOT NULL AND "
                                "scheduled_at<=? ORDER BY scheduled_at", (now,)):
            clip = self.db.clip(clip["id"])          # you may have edited it while the one before was uploading
            if clip["status"] != "approved" or not clip["scheduled_at"] or clip["scheduled_at"] > now:
                continue
            if now - clip["scheduled_at"] > LATE_H * 3600:
                when = time.strftime("%d %b %H:%M", time.localtime(clip["scheduled_at"]))
                self._back_to_drafts(clip, f"Missed its time ({when}), so it's back in Drafts. Pick a new time.")
            elif media_missing(clip):
                self._back_to_drafts(clip, "Its photo or video is missing, so it didn't post.")
            elif targets := self.available(clip):
                self.publish(clip, targets)

    def queue(self) -> list[dict]:
        return self.db.all("SELECT * FROM clips WHERE status='approved' AND scheduled_at IS NULL "
                           "ORDER BY created_at, id")

    def next_slots(self) -> list[float]:
        """Upcoming queue slots, including one that has just come and is still waiting to be used."""
        last = float(self._limits().get("last_slot", 0))
        return slot_times(self.p["slots"], max(last, time.time() - SLOT_GRACE_H * 3600))

    def _post_from_queue(self, behind=()):
        """One post from the queue at each posting time. An empty queue lets the slot pass."""
        st = self._limits()
        if "last_slot" not in st:                    # first run: start with the next slot, not one just gone
            self._save_limits(last_slot=time.time())
            return
        slot = max((t for t in self.next_slots() if t <= time.time()), default=None)
        if slot is None:
            return
        for clip in self.queue():
            if media_missing(clip):
                self._back_to_drafts(clip, "Its photo or video is missing, so it didn't post.")
                continue
            if dup := self.same_moment(clip):        # the same moment twice reads as spam to the platforms
                self.db.set_clip(clip["id"], status="rejected", results=f"same moment as #{dup}, already posted")
                continue
            if targets := self.available(clip, behind):
                self.publish(clip, targets)
                if self.db.clip(clip["id"])["status"] != "approved":     # back in the queue = network down: retry
                    self._save_limits(last_slot=slot)
                return
        if not self.queue():
            self._save_limits(last_slot=slot)

    # ---- platform limits and catch-up ----------------------------------------------------------
    # Every platform caps how much one account may post through its API in a rolling day (YouTube ~10
    # for a new channel, TikTok ~15, and deleting posts doesn't give any back). A clip that can't go to a
    # platform yet (it's full, paused after refusing, or the post failed) is posted everywhere else at once
    # and waits in that platform's catch-up list: oldest first, one at a time.

    LIMIT_WORDS = ("uploadlimitexceeded", "exceeded the number of videos", "spam_risk_too_many_posts",
                   "too many posts", "daily post cap", "daily upload cap", "too_many_pending_share",
                   "rate limit", "rate_limit", "quota", "too many requests", "429")
    MAX_TRIES = 3          # a post that keeps failing for another reason stops after this many attempts
    MAX_ATTEMPTS = 3       # never send one clip to one platform more than this many times, for any reason
    # YouTube errors that prove nothing was uploaded, so trying again can't make a duplicate. Any other
    # YouTube failure may have published the video anyway: "The request cannot be completed because you have
    # exceeded your quota" arrives AFTER the video is inserted (Nov 2026: 13 retries of these made duplicate
    # Shorts, and YouTube stopped showing the channel's Shorts to anyone).
    YT_NOTHING_UPLOADED = ("failed to start youtube resumable upload", "uploadlimitexceeded",
                           "exceeded the number of videos", "could not upload", "media download failed")
    RETRY_AFTER_MIN = 15   # wait this long before trying a failed post again

    def _limits_path(self) -> Path:
        return self.cfg.data_dir / "platform_limits.json"

    def _limits(self) -> dict:
        try:
            st = json.loads(self._limits_path().read_text())
        except Exception:
            st = {}
        if "since" not in st:   # first run: only catch up on clips from the last few hours, never old tests
            st["since"] = time.time() - 6 * 3600
            self._limits_path().write_text(json.dumps(st))
        return st

    def _save_limits(self, **changes):
        st = {**self._limits(), **changes}
        tmp = self._limits_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(st))
        tmp.replace(self._limits_path())

    def daily_limit(self, plat: str) -> int:
        lim = dict({"tiktok": 15, "youtube": 10, "instagram": 50, "x": 50},
                   **(self.p.get("platform_daily_limits") or {}))
        if plat == "youtube" and self.p.get("youtube_max_uploads_per_day"):
            lim["youtube"] = self.p["youtube_max_uploads_per_day"]
        return int(lim.get(plat, 50))

    def paused_until(self, plat: str) -> float:
        return float((self._limits().get("paused") or {}).get(plat, 0))

    def _pause(self, plat: str, minutes: float = 60):
        st = self._limits()
        first = float((st.get("paused") or {}).get(plat, 0)) < time.time()
        self._save_limits(paused={**(st.get("paused") or {}), plat: time.time() + minutes * 60})
        if first:
            name = NAMES.get(plat, plat)
            log.warning("%s posting limit reached: pausing %s, retrying hourly; posts still go elsewhere",
                        name, name)
            extra = " Verifying the channel with a phone number at youtube.com/verify can raise the limit." \
                if plat == "youtube" else ""
            self.n.error(f"{name} says the account has hit its daily posting limit. Posts keep going to the "
                         f"other platforms; {name} catches up by itself as the limit frees up.{extra}")

    def maybe_posted(self, plat: str, err: str) -> bool:
        """True when a failure might still have published the post: never retry those automatically."""
        e = (err or "").lower()
        if plat != "youtube" or e == "pending":
            return False
        return not any(w in e for w in self.YT_NOTHING_UPLOADED)

    def is_limit_error(self, err: str) -> bool:
        e = (err or "").lower()
        return any(w in e for w in self.LIMIT_WORDS)

    def backlog(self, plat: str) -> list[dict]:
        """Posted clips that haven't reached this platform yet, in the order they should go."""
        since = max(time.time() - 72 * 3600, float(self._limits()["since"]))
        rows = self.db.all(
            "SELECT c.* FROM clips c WHERE c.status='posted' AND c.kind!='test' AND c.posted_at>? AND NOT EXISTS ("
            "SELECT 1 FROM posts p WHERE p.clip_id=c.id AND p.platform=? AND p.ok=1)", (since, plat))
        out = []
        for c in rows:
            if not self.can_take(plat, c):
                continue
            if media_missing(c):
                continue                             # its media is gone: it can't catch up, don't block the queue
            fails = [r for r in self.db.all("SELECT error, posted_at FROM posts WHERE clip_id=? AND platform=? "
                                            "AND ok=0", (c["id"], plat))]
            if len(fails) >= self.MAX_ATTEMPTS or any(self.maybe_posted(plat, r["error"]) for r in fails):
                continue                             # tried enough, or it may already be up: never a duplicate
            real = [r for r in fails if not self.is_limit_error(r["error"])]
            if len(real) >= self.MAX_TRIES:
                continue                             # keeps failing for another reason: leave it
            if real and time.time() - max(r["posted_at"] for r in real) < self.RETRY_AFTER_MIN * 60:
                c["_not_yet"] = True
            out.append(c)
        out.sort(key=lambda c: c["posted_at"])
        return out

    def _catch_up(self, plat: str) -> bool:
        """Send the next waiting clip to this platform when there's room. True while it's behind or paused."""
        accs = self.accounts.get(plat) or []
        if not accs:
            return False
        a = accs[0]
        if time.time() < self.paused_until(plat):
            return True
        waiting = self.backlog(plat)
        if not waiting:
            return False
        if self.db.posts_last_24h(a["id"]) >= self.daily_limit(plat):
            return True                              # stay under the platform's own limit
        if time.time() - self.db.last_post_time(a["id"]) < self.p["min_minutes_between_posts"] * 60:
            return True
        ready = [c for c in waiting if not c.get("_not_yet")]
        if not ready:
            return True
        clip = ready[0]
        log.info("%s catch-up: sending post %s (%d waiting)", plat, clip["id"], len(waiting))
        self.publish(clip, [(plat, a)])
        return True

    def same_moment(self, clip) -> int | None:
        """A posted clip from the same stream that covers most of the same seconds, if there is one."""
        if not clip.get("session_id") or clip.get("wall_start") is None:
            return None
        a0, a1 = float(clip["wall_start"]), float(clip["wall_start"]) + float(clip.get("duration") or 0)
        for o in self.db.all("SELECT id, wall_start, duration FROM clips WHERE session_id=? AND id!=? AND "
                             "status IN ('posted','posting') AND wall_start IS NOT NULL",
                             (clip["session_id"], clip["id"])):
            b0, b1 = float(o["wall_start"]), float(o["wall_start"]) + float(o["duration"] or 0)
            shorter = max(1.0, min(a1 - a0, b1 - b0))
            if min(a1, b1) - max(a0, b0) > 0.5 * shorter:
                return o["id"]
        return None

    def _tiktok_video_url(self, account_id: str, after: float) -> str:
        """TikTok hands back only the profile link when a video is posted: find the video's own link in the
        account's feed (the newest video posted after `after` that isn't already recorded)."""
        from .money import item_time, item_url
        try:
            page = self.api.feed(account_id, limit=10)
        except Exception as e:
            log.info("tiktok feed lookup: %s", e)
            return ""
        data = page.get("data", []) if isinstance(page, dict) else (page or [])
        known = {r["url"] for r in self.db.all("SELECT url FROM posts WHERE account_id=?", (account_id,))}
        best = None
        for it in data:
            url, t = item_url(it), item_time(it)
            if url and "/video/" in url and url not in known and t and t >= after - 120:
                if best is None or t < best[0]:
                    best = (t, url)
        return best[1] if best else ""

    def publish(self, clip, targets):
        was = clip.get("status")                     # 'approved' = scheduled or queued; 'posted' = a catch-up/repost
        targets = self._drop_youtube_duplicates(clip, targets)
        if not targets:
            if was != "posted":                      # YouTube was the only target and already has this title
                self.db.set_clip(clip["id"], status="failed", results="YouTube already has a video with this title")
                self.n.error(f"#{clip['id']} {title_of(clip)} didn't post: YouTube already has a video with this "
                             f"title. Change the title and post it again.")
            return
        if not self.db.q("UPDATE clips SET status='posting' WHERE id=? AND status=?", (clip["id"], was)).rowcount:
            return                                   # moved back to Drafts or deleted a moment ago
        ids = [a["id"] for _, a in targets]
        try:
            work = self.cfg.data_dir / "work"
            media = [self.api.upload(upload_image(Path(m["file"]), work) if m["kind"] == "image"
                                     else upload_copy(Path(m["file"]), work)) for m in media_of(clip)]
            confs = [self._account_config(plat, a["id"], clip) for plat, a in targets]
            post_id = self.api.create_post(clip.get("caption") or "", media, ids, confs, f"post-{clip['id']}")
        except Exception as e:
            log.error("post %s failed: %s", clip["id"], e)
            tries = (clip.get("results") or "").count("network retry")
            if isinstance(e, UploadNetworkError) and was == "approved" and tries < self.MAX_TRIES:
                # nothing was posted because the network was down: put it back for the next tick
                self.db.set_clip(clip["id"], status="approved", results=((clip.get("results") or "")
                                                                         + f" network retry {tries + 1};")[-1000:])
                return
            if was == "posted":
                # a catch-up: it's still live elsewhere. Recorded per platform, so it stops after MAX_TRIES. An
                # error from the upload, or a refusal from Post for Me, proves nothing reached the platform.
                sure = isinstance(e, UploadNetworkError) or str(e).startswith("Post for Me ")
                for plat, a in targets:
                    self.db.log_post(clip["id"], a["id"], plat, "", False,
                                     ("could not upload: " if sure else "") + str(e)[:500])
                self.db.set_clip(clip["id"], status="posted")
                return
            self.db.set_clip(clip["id"], status="failed", results=str(e)[:1000])
            self.n.error(f"#{clip['id']} {title_of(clip)} didn't post: {e}"[:500])
            return
        for plat, a in targets:                      # reserve the slot now so limits hold while results arrive
            self.db.log_post(clip["id"], a["id"], plat, "", True, "pending", pfm_post_id=post_id)
        self.db.set_clip(clip["id"], status="posted", posted_at=time.time(), pfm_post_id=post_id)
        threading.Thread(target=self._collect, args=(clip, post_id, targets), daemon=True).start()

    def _collect(self, clip, post_id, targets):
        plat_of = {a["id"]: p for p, a in targets}
        name_of = {a["id"]: a["username"] for _, a in targets}
        results = []
        for _ in range(self.result_polls):
            time.sleep(self.result_poll_s)
            try:
                results = self.api.results(post_id)
            except Exception as e:
                log.warning("results poll: %s", e)
            if len(results) >= len(targets):
                break
        started = time.time() - self.result_poll_s * self.result_polls
        for r in results:      # swap TikTok's profile link for the video's own link
            pd = r.get("platform_data") or {}
            if r.get("success") and TIKTOK_PROFILE.search(pd.get("url", "")):
                sent = self.db.all("SELECT MIN(posted_at) t FROM posts WHERE clip_id=? AND account_id=? AND "
                                   "pfm_post_id=?", (clip["id"], r.get("social_account_id"), post_id))
                after = (sent[0]["t"] if sent and sent[0]["t"] else started)
                for _ in range(self.tiktok_link_tries):
                    real = self._tiktok_video_url(r.get("social_account_id"), after)
                    if real:
                        r["platform_data"] = {**pd, "url": real}
                        break
                    time.sleep(self.result_poll_s)
        links = []
        for r in results:
            aid = r.get("social_account_id")
            url = (r.get("platform_data") or {}).get("url", "")
            ok = bool(r.get("success"))
            err = str(r.get("error") or "")
            if not ok:
                err = result_error(r) or err             # keep the platform's own reason, not just "failed"
            self.db.q("UPDATE posts SET url=?, ok=?, error=? WHERE clip_id=? AND account_id=? AND pfm_post_id=?",
                      (url, int(ok), err, clip["id"], aid, post_id))
            links.append((f"{plat_of.get(aid, '?')} @{name_of.get(aid, aid)}", url, ok, err))
        if not links:
            links = [("all", "", False, "no results returned yet — check the Post for Me dashboard")]
        try:   # keep what other posts of this clip recorded (e.g. the separate X post): merge by account
            kept = {r["social_account_id"]: r for r in json.loads((self.db.clip(clip["id"]) or {}).get("results")
                                                                  or "[]") if isinstance(r, dict)}
        except Exception:
            kept = {}
        for r in summarise_results(results):
            kept[r["social_account_id"]] = r
        self.db.set_clip(clip["id"], results=json.dumps(list(kept.values()))[:20000])
        for r in results:
            if not r.get("success"):
                plat, err = plat_of.get(r.get("social_account_id"), "?"), result_error(r)
                log.warning("post %s failed on %s: %s", clip["id"], plat, err)
                if self.maybe_posted(plat, err):
                    found = self._find_uploaded(r.get("social_account_id"), clip)
                    if found:
                        self.db.q("UPDATE posts SET ok=1, error='', url=? WHERE clip_id=? AND account_id=? AND "
                                  "pfm_post_id=?", (found, clip["id"], r.get("social_account_id"), post_id))
                        log.info("post %s did reach %s despite the error: %s", clip["id"], plat, found)
                    else:
                        self.n.error(f"YouTube returned an error for #{clip['id']} that can happen after the "
                                     f"video was already uploaded, so it will NOT be retried (retrying made "
                                     f"duplicates before). Check YouTube Studio → Content for it.")
                if self.is_limit_error(err):
                    self._pause(plat)
        self.n.posted_links(title_of(clip), clip["id"], links)

    def _drop_youtube_duplicates(self, clip, targets):
        """Last check before a YouTube upload: never upload a clip the channel already has, or a second video
        with the same title (YouTube treats repeated uploads as spam and stops showing the channel's Shorts)."""
        keep = []
        for plat, a in targets:
            if plat != "youtube":
                keep.append((plat, a))
                continue
            rows = self.db.all("SELECT ok, error FROM posts WHERE clip_id=? AND platform='youtube'", (clip["id"],))
            if any(r["ok"] or (self.maybe_posted("youtube", r["error"]) and not r["error"].startswith("deleted"))
                   for r in rows):
                log.warning("post %s: not uploading to YouTube, it is (or may already be) on the channel", clip["id"])
                continue
            title = self._account_config("youtube", a["id"], clip).get("configuration", {}).get("title", "")
            same = self.db.all("SELECT p.clip_id FROM posts p JOIN clips c ON c.id=p.clip_id WHERE "
                               "p.platform='youtube' AND p.ok=1 AND p.clip_id!=? AND LOWER(COALESCE(NULLIF(c.yt_title,''),"
                               "c.hook))=LOWER(?)", (clip["id"], title))
            found = self._find_uploaded(a["id"], clip)
            if same or found:
                why = f"same title as #{same[0]['clip_id']}" if same else "already on the channel"
                log.warning("post %s: not uploading to YouTube (%s): %s", clip["id"], why, title)
                if found:
                    self.db.log_post(clip["id"], a["id"], "youtube", found, True, "")
                else:
                    self.db.log_post(clip["id"], a["id"], "youtube", "", False, f"skipped: {why}")
                continue
            keep.append((plat, a))
        return keep

    def _find_uploaded(self, account_id: str, clip: dict) -> str:
        """Look for the clip on the channel after an unclear error: its title among the newest uploads."""
        from .money import item_url
        want = re.sub(r"\W+", "", title_of(clip).lower())
        if not want:
            return ""
        try:
            page = self.api.feed(account_id, limit=15)
        except Exception as e:
            log.info("feed lookup after unclear YouTube error failed: %s", e)
            return ""
        known = {r["url"] for r in self.db.all("SELECT url FROM posts WHERE account_id=? AND url!=''", (account_id,))}
        for it in (page.get("data", []) if isinstance(page, dict) else page or []):
            text = " ".join(str(it.get(k) or "") for k in ("title", "caption", "text", "description"))
            url = item_url(it)
            if url and url not in known and want in re.sub(r"\W+", "", text.lower()):
                return url
        return ""

    def repost_failed(self, clip_id: int) -> list[str]:
        with self.lock:
            return self._repost_failed(clip_id)

    def _repost_failed(self, clip_id: int) -> list[str]:
        """Post a clip where it failed or never went (for example TikTok), leaving the accounts it reached alone."""
        clip = self.db.clip(clip_id)
        if not clip or clip["status"] not in ("posted", "failed"):
            raise ValueError(f"#{clip_id} hasn't been posted yet")
        if media_missing(clip):
            raise ValueError("its photo or video has been deleted, so it can't be sent again")
        rows = self.db.all("SELECT account_id, platform, ok, error FROM posts WHERE clip_id=?", (clip_id,))
        reached = {r["account_id"] for r in rows if r["ok"]
                   or self.maybe_posted(r["platform"], r["error"])}     # may already be up: no duplicate
        targets = [(p, a) for p, accs in self.accounts.items() for a in accs if a["id"] not in reached
                   and self.can_take(p, clip)]                          # failed, or never posted there
        if not targets:
            return []
        self.db.q("DELETE FROM posts WHERE clip_id=? AND ok=0", (clip_id,))
        self.publish(clip, targets)
        return [p for p, _ in targets]

    def _take_repost_requests(self):
        """data/repost_requests.json: clip ids to post again where they failed (written by the dashboard or by hand)."""
        path = self.cfg.data_dir / "repost_requests.json"
        if not path.exists():
            return
        try:
            ids = json.loads(path.read_text())
        except Exception:
            ids = []
        path.unlink(missing_ok=True)
        for cid in ids:
            try:
                plats = self.repost_failed(int(cid))
                log.info("reposting %s to %s", cid, plats or "nothing (no failed platforms)")
            except Exception as e:
                log.error("repost of %s failed: %s", cid, e)
                self.n.error(f"Couldn't repost #{cid}: {e}")

    def stop(self):
        self.stop_evt.set()
