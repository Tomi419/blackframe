"""Publishes approved clips to TikTok / Instagram Reels / YouTube Shorts / X through Post for Me.

Campaign clips (a streamer with a live campaign in data/campaigns.json) jump the queue, carry the brief's
disclosure and caption text on the campaign's platforms, and Discord pings you with each link the moment it is
live, because campaigns only accept links submitted within 30 minutes of posting.
"""
from __future__ import annotations

import json
import re
import logging
import threading
import time
from pathlib import Path

import requests

from .money import CampaignStore, campaign_caption
from .render import clean, upload_copy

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
        """Upload the video. Network errors are retried here (an upload posts nothing, so retrying is safe)."""
        for attempt in range(1, tries + 1):
            try:
                r = requests.post(f"{BASE}/media/create-upload-url", headers=self.h, json={}, timeout=30)
                r.raise_for_status()
                j = r.json()
                with file.open("rb") as f:
                    put = requests.put(j["upload_url"], data=f, headers={"Content-Type": "video/mp4"}, timeout=600)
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

    def create_post(self, caption, media_url, account_ids, account_configs, external_id) -> str:
        body = {"caption": caption.strip(), "social_accounts": account_ids, "media": [{"url": media_url}],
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
        r = requests.post(f"{BASE}/social-accounts/auth-url", headers=self.h,
                          json={"platform": platform, "permissions": ["posts", "feeds"]}, timeout=30)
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


def x_caption(text: str, limit: int = 280) -> str:
    """X allows 280 characters: keep the caption line, then add whole hashtags while they fit."""
    head, _, tags = text.partition("\n\n")
    out, sep = head[:limit].rstrip(), "\n\n"
    for t in tags.split():
        if len(out) + len(sep) + len(t) > limit:
            break
        out, sep = out + sep + t, " "
    return out


# Hashtags each platform rewards (more is ignored or reads as spam): Instagram allows at most 5 per post,
# YouTube ignores every hashtag past 15 and shows the first 3 above the title, TikTok search reads the
# caption itself, X readers skip tag walls.
TAG_LIMITS = {"instagram": 5, "tiktok": 5, "youtube": 3, "x": 2}
GENERIC_TAGS = {"#fyp", "#foryou", "#foryoupage", "#fy", "#viral", "#viralvideo", "#clips", "#clip", "#reels",
                "#explore", "#trending", "#explorepage", "#tiktok", "#shorts", "#xyzbca"}
TIKTOK_PROFILE = re.compile(r"tiktok\.com/@[^/?#]+/?$")


def fit_tags(text: str, limit: int, required=()) -> str:
    """Keep at most `limit` hashtags: required ones (campaign tags, #ad) always, then the first others in
    order. Generic tags (#fyp, #viral …) never. Text outside hashtags is left as it is."""
    req = {t.lower() for t in required}
    tags = re.findall(r"(?<!\w)#\w+", text)
    keep, seen = [], set()
    for t in tags:
        if t.lower() in req and t.lower() not in seen:
            keep.append(t.lower()); seen.add(t.lower())
    for t in tags:
        tl = t.lower()
        if len(keep) >= max(limit, len(req)):
            break
        if tl not in seen and tl not in GENERIC_TAGS:
            keep.append(tl); seen.add(tl)
    used: set = set()

    def sub(m):
        tl = m.group(0).lower()
        if tl in keep and tl not in used:
            used.add(tl)
            return m.group(0)
        return ""
    out = re.sub(r"(?<!\w)#\w+", sub, text)
    out = "\n".join(re.sub(r"[ \t]{2,}", " ", line).strip() for line in out.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", out).strip()


class Poster(threading.Thread):
    def __init__(self, cfg, db, notifier):
        super().__init__(daemon=True, name="poster")
        self.cfg, self.db, self.n = cfg, db, notifier
        self.api = PostForMe(cfg.env("POST_FOR_ME_API_KEY"))
        self.accounts: dict[str, list[dict]] = {}   # platform -> [{id, username}]
        self.raw_accounts: dict[str, dict] = {}     # id -> what Post for Me returned (for follower counts)
        self.campaigns = CampaignStore(cfg.data_dir / "campaigns.json", [s.name for s in cfg.streamers])
        self.stop_evt = threading.Event()
        self.result_poll_s, self.result_polls = 30.0, 40   # ~20 min for TikTok/YouTube processing
        self.tiktok_link_tries = 6                          # ~3 min to find a new TikTok in the feed
        self.tick_s = 20.0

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
        if not any(self.accounts.values()):
            self.n.error("No connected social accounts found in Post for Me — connect TikTok/IG/YouTube "
                         "in the Post for Me dashboard.")

    def _account_config(self, plat, acc_id, clip, campaign=None):
        c = dict(self.p.get(plat, {}) or {})
        if plat == "youtube":
            c["title"] = clean(re.sub(r"\s*#\w+", "", clip.get("yt_title") or clip["hook"])).strip()[:95]
        caption = self._caption(clip, self._streamer_tags(clip))
        required = []
        if campaign:
            caption = campaign_caption(caption, campaign["camps"], clip["streamer"])
            required = [t for cm in campaign["camps"] for t in
                        (cm.get("tags", "") + " " + cm.get("disclosure", "")).split() if t.startswith("#")]
            if plat == "tiktok":
                c["disclose_branded_content"] = True   # TikTok's paid-partnership label: undisclosed paid
                                                       # posts can be kept off the For You feed
        caption = fit_tags(clean(caption), TAG_LIMITS.get(plat, 5), required)
        c["caption"] = x_caption(caption) if plat == "x" else caption
        return {"social_account_id": acc_id, "configuration": c}

    @property
    def p(self):
        return self.cfg["posting"]          # read live, so changed settings apply straight away

    def is_gta(self, clip) -> bool:
        rows = self.db.all("SELECT category, title FROM sessions WHERE id=?", (clip.get("session_id") or 0,))
        text = " ".join(str(v or "") for v in (rows[0].values() if rows else [])) + " " + str(clip.get("hook", ""))
        return bool(re.search(r"grand theft auto vi|gta ?(6|vi)\b", text, re.I))

    def campaign_for(self, clip) -> dict | None:
        """Every live campaign the clip qualifies for, merged into one group: one post carries all their
        caption rules, and the same link is submitted to each (briefs like CORE + Lacy allow that)."""
        camps = self.campaigns.for_row(clip)       # your own videos never qualify
        if not camps:
            return None
        return {"id": ",".join(c["id"] for c in camps), "name": " + ".join(c["name"] for c in camps),
                "url": camps[0].get("url", ""), "camps": camps,
                "links": [(c["name"], c.get("url", "")) for c in camps],
                "platforms": sorted({pl for c in camps for pl in c["platforms"]}),
                "on_screen": next((c["on_screen"] for c in camps if c.get("on_screen")), "")}

    def _streamer_tags(self, clip):
        s = next((s for s in self.cfg.streamers if s.name == clip["streamer"]), None)
        return s.hashtags if s else []

    def _caption(self, clip, streamer_tags):
        tags = json.loads(clip["hashtags"] or "[]") if isinstance(clip["hashtags"], str) else clip["hashtags"]
        seen, all_tags = set(), []
        gta = self.is_gta(clip) if "session_id" in clip else True
        base = [t for t in self.p["base_hashtags"] if gta or "gta" not in t.lower()]   # no #GTA6 on non-GTA
        for t in [*tags, *streamer_tags, *base]:
            t = "#" + t.lstrip("#").replace(" ", "")
            if t.lower() in GENERIC_TAGS:
                continue
            if t.lower() not in seen:
                seen.add(t.lower())
                all_tags.append(t)
        return f"{clip['caption']}\n\n{' '.join(all_tags[:10])}"

    def recover(self):
        """After a restart: finish what the last run was in the middle of.
        - posts sent to Post for Me whose links were never collected get collected now;
        - a clip left 'posting' goes back in the queue if nothing was sent, else counts as posted."""
        since = time.time() - 24 * 3600
        for clip in self.db.all("SELECT * FROM clips WHERE status='posting'"):
            sent = self.db.all("SELECT 1 FROM posts WHERE clip_id=? AND ok=1", (clip["id"],))
            self.db.set_clip(clip["id"], status="posted" if sent else "approved")
            log.info("clip %s was mid-post at restart: now %s", clip["id"], "posted" if sent else "queued again")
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
            camp = None
            if rs[0].get("campaign"):
                camps = [c for c in (self.campaigns.get(i) for i in rs[0]["campaign"].split(",")) if c]
                if camps:
                    camp = {"id": rs[0]["campaign"], "name": " + ".join(c["name"] for c in camps),
                            "url": camps[0].get("url", ""), "camps": camps,
                            "links": [(c["name"], c.get("url", "")) for c in camps]}
            log.info("collecting links for clip %s (%s) after restart", cid, pid)
            threading.Thread(target=self._collect, args=(clip, pid, targets, camp), daemon=True).start()

    def run(self):
        try:
            self.load_accounts()
        except Exception as e:
            log.error("Post for Me account load failed: %s", e)
            self.n.error(f"Post for Me: could not list accounts ({e}). Check POST_FOR_ME_API_KEY.")
        try:
            self.recover()
        except Exception as e:
            log.exception("recovery after restart failed: %s", e)
        while not self.stop_evt.is_set():
            try:
                self.tick()
            except Exception as e:
                log.exception("poster tick failed: %s", e)
            self.stop_evt.wait(self.tick_s)

    def check_reviews(self):
        for c in self.db.all("SELECT * FROM clips WHERE status='pending_review' AND discord_msg_id IS NOT NULL "
                             "AND discord_msg_id != ''"):
            verdict = self.n.review_decision(c["discord_msg_id"])
            if verdict:
                self.db.set_clip(c["id"], status=verdict)
                text = (f"✅ Clip #{c['id']} approved, queued for posting." if verdict == "approved"
                        else f"🗑️ Clip #{c['id']} binned.")
                self.n.ack(c["discord_msg_id"], text)

    def tick(self):
        self._take_repost_requests()
        if time.time() - getattr(self, "_pruned_at", 0) > 3600:
            self._pruned_at = time.time()
            for name in self.campaigns.prune():
                log.info("removed finished campaign %s", name)
                self.n.error(f"Removed the finished campaign {name}.")
        if self.cfg["posting"]["mode"] == "review":
            self.check_reviews()
        cutoff = time.time() - self.p["drop_if_older_than_hours"] * 3600
        self.db.q("UPDATE clips SET status='expired' WHERE status IN ('approved','pending_review') AND created_at<?",
                  (cutoff,))
        behind = {plat for plat in list(self.accounts) if self._catch_up(plat)}
        queue = self.db.all("SELECT * FROM clips WHERE status='approved' ORDER BY score DESC, created_at DESC")
        # campaign clips first: you approved them just now, so you're around to submit the links in time
        # campaign clips first (you're around to submit), then GTA 6 clips, then the rest, best first
        queue.sort(key=lambda c: (self.campaign_for(c) is None, not self.is_gta(c)))
        x_max = float(self.p.get("x_max_seconds", 140))
        for clip in queue:
            camp = self.campaign_for(clip)
            gap = self.p.get("campaign_min_minutes_between_posts", 10) if camp else self.p["min_minutes_between_posts"]
            # GTA 6 clips aren't held back by the daily cap (the gap between posts still applies)
            capped = not (self.p.get("gta_ignores_daily_cap", True) and self.is_gta(clip))
            targets, waiting = [], False
            for plat, accs in self.accounts.items():
                if plat == "x" and (clip.get("duration") or 0) > x_max:
                    continue                         # X caps video length for accounts without Premium
                if plat in behind:
                    continue                         # this platform is catching up on its own (see _catch_up)
                for a in accs:
                    if self.db.posts_last_24h(a["id"]) >= self.daily_limit(plat):
                        continue                     # the platform's own limit, GTA or not: it catches up later
                    if capped and self.db.posts_last_24h(a["id"]) >= self.p["max_posts_per_day_per_account"]:
                        continue                     # full for today: this clip goes without it
                    if time.time() - self.db.last_post_time(a["id"]) < gap * 60:
                        waiting = True               # free again in a few minutes
                        continue
                    targets.append((plat, a))
            if waiting or not targets:
                return  # post to every platform together once all have a free slot — try again next minute
            dup = self.same_moment(clip)
            if dup:      # posting the same moment twice reads as spam to the platforms and splits its views
                self.db.set_clip(clip["id"], status="rejected", results=f"same moment as clip #{dup}, already posted")
                log.info("clip %s skipped: same moment as clip %s", clip["id"], dup)
                continue
            self.publish(clip, targets)

    # ---- platform limits and catch-up ----------------------------------------------------------
    # Every platform caps how much one account may post through its API in a rolling day (YouTube ~10
    # for a new channel, TikTok ~15, and deleting posts doesn't give any back). A clip that can't go to a
    # platform yet (it's full, paused after refusing, or the post failed) is posted everywhere else at once
    # and waits in that platform's catch-up list: GTA 6 first, then best score, one at a time.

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

    def daily_limit(self, plat: str) -> int:
        lim = dict({"tiktok": 15, "youtube": 10, "instagram": 50, "x": 50},
                   **(self.p.get("platform_daily_limits") or {}))
        if plat == "youtube" and self.p.get("youtube_max_uploads_per_day"):
            lim["youtube"] = self.p["youtube_max_uploads_per_day"]
        return int(lim.get(plat, 50))

    def paused_until(self, plat: str) -> float:
        return float((self._limits().get("paused") or {}).get(plat, 0))

    def youtube_blocked_until(self) -> float:
        return self.paused_until("youtube")

    def _pause(self, plat: str, minutes: float = 60):
        st = self._limits()
        first = float((st.get("paused") or {}).get(plat, 0)) < time.time()
        st.setdefault("paused", {})[plat] = time.time() + minutes * 60
        self._limits_path().write_text(json.dumps(st))
        if first:
            name = {"x": "X", "youtube": "YouTube", "tiktok": "TikTok"}.get(plat, plat.title())
            log.warning("%s posting limit reached: pausing %s, retrying hourly; clips still post elsewhere",
                        name, name)
            extra = " Verifying the channel with a phone number at youtube.com/verify can raise the limit." \
                if plat == "youtube" else ""
            self.n.error(f"{name} says the account has hit its daily posting limit. Clips keep posting to the "
                         f"other platforms; {name} catches up by itself (GTA 6 first) as the limit frees up.{extra}")

    def _block_youtube(self, minutes: float = 60):
        self._pause("youtube", minutes)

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
        x_max = float(self.p.get("x_max_seconds", 140))
        rows = self.db.all(
            "SELECT c.* FROM clips c WHERE c.status='posted' AND c.posted_at>? AND NOT EXISTS ("
            "SELECT 1 FROM posts p WHERE p.clip_id=c.id AND p.platform=? AND p.ok=1)", (since, plat))
        out = []
        for c in rows:
            if plat == "x" and (c.get("duration") or 0) > x_max:
                continue
            if not c.get("file") or not Path(c["file"]).is_file():
                continue                             # its video is gone: it can't catch up, don't block the queue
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
        out.sort(key=lambda c: (not self.is_gta(c), -(c.get("score") or 0), c["posted_at"]))
        return out

    def youtube_backlog(self) -> list[dict]:
        return self.backlog("youtube")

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
        log.info("%s catch-up: posting clip %s (%d waiting)", plat, clip["id"], len(waiting),
                 extra={"event": "catch_up", "clip_id": clip["id"], "platform": plat, "waiting": len(waiting)})
        self.publish(clip, [(plat, a)])
        if (self.db.clip(clip["id"]) or {}).get("status") == "failed":
            self.db.set_clip(clip["id"], status="posted")    # it's still live everywhere else
        return True

    def _youtube_catch_up(self) -> bool:
        return self._catch_up("youtube")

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

    def _campaign_media(self, clip, campaign) -> Path:
        """The clip with the brief's on-screen disclosure burned in for the first few seconds, if it asks for one."""
        src = Path(clip["file"])
        text = (campaign.get("on_screen") or "").strip()
        if not text:
            return src
        out = src.with_name(f"{src.stem}_{campaign['id'].replace(',', '+')}.mp4")
        if not out.exists():
            from .render import clean, upload_copy, add_disclosure
            add_disclosure(src, out, text, float(self.p.get("disclosure_seconds", 3)), self.cfg["render"],
                           self.cfg.data_dir / "work")
        return out

    def publish(self, clip, targets):
        was = clip.get("status")                     # 'approved' = from the queue; 'posted' = a catch-up/repost
        targets = self._drop_youtube_duplicates(clip, targets)
        if not targets:
            if was == "posted":
                return
            self.db.set_clip(clip["id"], status="posted", posted_at=time.time())
            return
        self.db.set_clip(clip["id"], status="posting")
        streamer = next((s for s in self.cfg.streamers if s.name == clip["streamer"]), None)
        campaign = self.campaign_for(clip)
        camp_t = [(p, a) for p, a in targets if campaign and p in campaign["platforms"]]
        plain_t = [(p, a) for p, a in targets if (p, a) not in camp_t]
        post_ids, errors, net_only = [], [], True
        for group, camp in ((camp_t, campaign), (plain_t, None)):
            if not group:
                continue
            try:
                media = self.api.upload(upload_copy(self._campaign_media(clip, camp) if camp
                                                    else Path(clip["file"])))
                caption = self._caption(clip, streamer.hashtags if streamer else [])
                if camp:
                    caption = campaign_caption(caption, camp["camps"], clip["streamer"])
                confs = [self._account_config(p, a["id"], clip, camp) for p, a in group]
                post_id = self.api.create_post(caption, media, [a["id"] for _, a in group], confs,
                                               external_id=f"clip-{clip['id']}" + (f"-{camp['id']}" if camp else ""))
                post_ids.append(post_id)
                for plat, a in group:  # reserve the slot now so rate limits hold while results arrive
                    self.db.log_post(clip["id"], a["id"], plat, "", True, "pending",
                                     campaign=camp["id"] if camp else None, pfm_post_id=post_id)
                threading.Thread(target=self._collect, args=(clip, post_id, group, camp), daemon=True).start()
            except Exception as e:
                log.error("post failed for clip %s: %s", clip["id"], e)
                errors.append(str(e))
                net_only = net_only and isinstance(e, UploadNetworkError)
        if post_ids:
            done = dict(status="posted", posted_at=time.time(), pfm_post_id=",".join(post_ids))
            if camp_t and campaign:
                done["campaign"] = campaign["id"]
            self.db.set_clip(clip["id"], **done)
            if errors:
                self.n.error(f"Clip #{clip['id']} only partly posted: {errors[0][:300]}")
        elif errors and net_only and was == "approved" and \
                (clip.get("results") or "").count("network retry") < self.MAX_TRIES:
            # nothing was posted because the network was down: put it back in the queue for the next tick
            tries = (clip.get("results") or "").count("network retry") + 1
            self.db.set_clip(clip["id"], status="approved",
                             results=((clip.get("results") or "") + f" network retry {tries};")[-1000:])
            log.warning("clip %s: network down, back in the queue (network retry %d)", clip["id"], tries)
        else:
            self.db.set_clip(clip["id"], status="failed", results=("; ".join(errors))[:1000])
            self.n.error(f"Posting clip #{clip['id']} failed: {errors[0] if errors else 'no targets'}")

    def _collect(self, clip, post_id, targets, campaign=None):
        plat_of = {a["id"]: p for p, a in targets}
        name_of = {a["id"]: a["username"] for _, a in targets}
        results, pinged = [], set()
        for _ in range(self.result_polls):
            time.sleep(self.result_poll_s)
            try:
                results = self.api.results(post_id)
            except Exception as e:
                log.warning("results poll: %s", e)
            if campaign:   # ping each campaign link the moment it exists: the 30-minute clock is running
                for r in results:
                    aid, url = r.get("social_account_id"), (r.get("platform_data") or {}).get("url", "")
                    if url and r.get("success") and aid not in pinged and not TIKTOK_PROFILE.search(url):
                        pinged.add(aid)
                        self.db.q("UPDATE posts SET url=?, ok=1, error='', posted_at=? WHERE clip_id=? AND "
                                  "account_id=? AND pfm_post_id=?", (url, time.time(), clip["id"], aid, post_id))
                        self.n.campaign_submit(clip, campaign, plat_of.get(aid, "?"), url,
                                               time.time() + 30 * 60)
            if len(results) >= len(targets):
                break
        started = time.time() - self.result_poll_s * self.result_polls
        for r in results:      # swap TikTok's profile link for the video's own link (campaigns need it)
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
            aid, url = r.get("social_account_id"), (r.get("platform_data") or {}).get("url", "")
            if campaign and r.get("success") and url and aid not in pinged:
                pinged.add(aid)
                self.db.q("UPDATE posts SET url=?, ok=1, error='' WHERE clip_id=? AND account_id=? AND "
                          "pfm_post_id=?", (url, clip["id"], aid, post_id))
                self.n.campaign_submit(clip, campaign, plat_of.get(aid, "?"), url, time.time() + 25 * 60)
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
                log.warning("clip %s failed on %s: %s", clip["id"], plat, err,
                            extra={"event": "post_failed", "clip_id": clip["id"], "platform": plat})
                if self.maybe_posted(plat, err):
                    found = self._find_uploaded(r.get("social_account_id"), clip)
                    if found:
                        self.db.q("UPDATE posts SET ok=1, error='', url=? WHERE clip_id=? AND account_id=? AND "
                                  "pfm_post_id=?", (found, clip["id"], r.get("social_account_id"), post_id))
                        log.info("clip %s did reach %s despite the error: %s", clip["id"], plat, found)
                    else:
                        self.n.error(f"YouTube returned an error for clip #{clip['id']} that can happen after the "
                                     f"video was already uploaded, so it will NOT be retried (retrying made "
                                     f"duplicates before). Check YouTube Studio → Content for it.")
                if self.is_limit_error(err):
                    self._pause(plat)
        self.n.posted_links(clip, links, campaign)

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
                log.warning("clip %s: not uploading to YouTube, it is (or may already be) on the channel", clip["id"])
                continue
            title = self._account_config("youtube", a["id"], clip).get("configuration", {}).get("title", "")
            same = self.db.all("SELECT p.clip_id FROM posts p JOIN clips c ON c.id=p.clip_id WHERE "
                               "p.platform='youtube' AND p.ok=1 AND p.clip_id!=? AND LOWER(COALESCE(NULLIF(c.yt_title,''),"
                               "c.hook))=LOWER(?)", (clip["id"], clip.get("yt_title") or clip.get("hook") or ""))
            found = self._find_uploaded(a["id"], clip)
            if same or found:
                why = f"same title as clip #{same[0]['clip_id']}" if same else "already on the channel"
                log.warning("clip %s: not uploading to YouTube (%s): %s", clip["id"], why, title)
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
        want = re.sub(r"\W+", "", (clean(re.sub(r"\s*#\w+", "", clip.get("yt_title") or clip.get("hook") or ""))
                                   .strip()[:95]).lower())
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
        """Post a clip where it failed or never went (for example TikTok), leaving the accounts it reached alone."""
        clip = self.db.clip(clip_id)
        if not clip or clip["status"] not in ("posted", "failed"):
            raise ValueError(f"clip {clip_id} isn't a posted or failed clip")
        rows = self.db.all("SELECT account_id, platform, ok, error FROM posts WHERE clip_id=?", (clip_id,))
        reached = {r["account_id"] for r in rows if r["ok"]
                   or self.maybe_posted(r["platform"], r["error"])}     # may already be up: no duplicate
        x_max = float(self.p.get("x_max_seconds", 140))
        targets = [(p, a) for p, accs in self.accounts.items() for a in accs if a["id"] not in reached
                   and not (p == "x" and (clip.get("duration") or 0) > x_max)]   # failed, or never posted there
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
                log.info("reposting clip %s to %s", cid, plats or "nothing (no failed platforms)")
            except Exception as e:
                log.error("repost of clip %s failed: %s", cid, e)
                self.n.error(f"Couldn't repost clip #{cid}: {e}")

    def stop(self):
        self.stop_evt.set()
