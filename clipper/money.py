"""Money: paid clipping campaigns, and progress toward each platform's own payout programme.

Two ways these accounts earn:
  1. Clipping campaigns (Content Rewards and similar): pay per 1,000 views, or a share of a prize pool, from the
     first approved clip. Each campaign has a brief: required caption text, a disclosure, which platforms count,
     and the post link must be submitted within 30 minutes of posting. CampaignStore holds the campaigns you have
     joined; the poster tags matching clips and Discord pings you with the link to submit.
  2. Platform programmes (TikTok Creator Rewards, YouTube Partner Programme, X Original Content Rewards): need
     follower and view thresholds first. MoneyTracker reads each account's post views from Post for Me's account
     feed every few hours, works out how close each account is, and pings Discord once when one qualifies.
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

log = logging.getLogger("money")
SUBMIT_WINDOW_MIN = 30          # Content Rewards: submit the link within 30 minutes of posting
PLATFORMS = ("tiktok", "instagram", "youtube", "x")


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
                      "note": "Instagram has no open per-view payout in the UK. It earns through campaigns "
                              "and brand deals."},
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


# ───────────────────────── campaigns ─────────────────────────
SEEDS = [
    {"id": "kai-pool", "name": "Kai Cenat pool", "active": False,
     "url": "https://contentrewards.com/c/discover/clipping", "streamers": ["Kai Cenat"],
     "platforms": ["tiktok", "instagram", "youtube"], "disclosure": "#ad", "on_screen": "", "tags": "",
     "rate_per_1000": 0.0, "pool": "$10,000 shared pool, split by views", "min_views": 0, "ends": "", "any_game": True, "brief": "",
     "notes": "Find Kai's pool on Discover, read the brief, paste its required caption text into Tags, then "
              "switch it on."},
    {"id": "lacy-30-day", "name": "Lacy 30 Day pool", "active": False,
     "url": "https://contentrewards.com/c/campaigns/4479e5e2-9a00-489e-8b0c-345834f37cc7",
     "streamers": ["Lacy"], "platforms": ["tiktok", "instagram", "youtube"], "disclosure": "#ad",
     "on_screen": "", "tags": "", "rate_per_1000": 0.0, "pool": "$25,000 shared pool, split by views",
     "min_views": 1_000_000, "ends": "", "notes": "Rules at reachclipping.com/Lacy. You need 1,000,000 views "
                                                  "across your approved clips to get any share."},
    {"id": "core-pool", "name": "CORE pool", "active": False,
     "url": "https://contentrewards.com/c/campaigns/2886f500-f062-48dd-a9b4-9de5725f8186",
     "streamers": ["StableRonaldo", "Lacy"], "platforms": ["tiktok", "instagram", "youtube"],
     "disclosure": "#ad", "on_screen": "", "tags": "", "rate_per_1000": 0.0,
     "pool": "$20,000 shared pool, split by views", "min_views": 2_000_000, "ends": "",
     "notes": "Clips of CORE members. You need 2,000,000 views across your approved clips to get any share."},
]
FIELDS = {"id": str, "name": str, "active": bool, "url": str, "streamers": list, "platforms": list,
          "disclosure": str, "on_screen": str, "tags": str, "rate_per_1000": float, "pool": str,
          "min_views": int, "ends": str, "notes": str, "any_game": bool, "brief": str, "past_videos_only": bool,
          "source_channel": str}


class CampaignError(ValueError):
    pass


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "campaign"


class CampaignStore:
    """Campaigns you've joined, kept in data/campaigns.json (seeded switched off on first run)."""

    def __init__(self, path: Path, streamer_names: list[str] | None = None):
        self.path, self.names = Path(path), set(streamer_names or [])
        self.lock = threading.Lock()
        if not self.path.exists():
            self._write(SEEDS)

    def _write(self, items):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, indent=2))
        tmp.replace(self.path)

    def all(self) -> list[dict]:
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return []

    def get(self, cid: str) -> dict | None:
        return next((c for c in self.all() if c["id"] == cid), None)

    def validate(self, c: dict) -> dict:
        out = {}
        for k, typ in FIELDS.items():
            default = [] if typ is list else (False if typ is bool else (0 if typ in (int, float) else ""))
            if k == "any_game":
                default = True        # campaigns pay for any clip of the streamer unless the brief says otherwise
            v = c.get(k, default)
            try:
                if typ is bool:
                    v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
                elif typ is list:
                    v = [x.strip() for x in (v if isinstance(v, list) else str(v).split(",")) if str(x).strip()]
                elif typ in (int, float):
                    v = typ(float(str(v).replace(",", "").replace("$", "") or 0))
                else:
                    v = str(v).strip()
            except (TypeError, ValueError):
                raise CampaignError(f"{k} must be a {typ.__name__}")
            out[k] = v
        if not out["name"]:
            raise CampaignError("give the campaign a name")
        out["id"] = out["id"] or _slug(out["name"])
        bad = [p for p in out["platforms"] if p not in PLATFORMS]
        if bad or not out["platforms"]:
            raise CampaignError(f"platforms must be some of {', '.join(PLATFORMS)}")
        if self.names and (unknown := [s for s in out["streamers"] if s not in self.names]):
            raise CampaignError(f"unknown streamer {', '.join(unknown)}")
        if not out["streamers"]:
            raise CampaignError("pick at least one streamer")
        if out["ends"]:
            try:
                dt.date.fromisoformat(out["ends"])
            except ValueError:
                raise CampaignError("end date must look like 2026-11-30")
        if out["url"] and not out["url"].startswith("https://"):
            raise CampaignError("campaign link must start with https://")
        if out["rate_per_1000"] < 0 or out["min_views"] < 0:
            raise CampaignError("rate and minimum views can't be negative")
        out["disclosure"], out["on_screen"] = out["disclosure"][:60], out["on_screen"][:60]
        out["tags"], out["notes"] = out["tags"][:300], out["notes"][:600]
        out["brief"] = out["brief"][:2000]
        out["source_channel"] = out["source_channel"][:200]
        return out

    def upsert(self, c: dict) -> dict:
        c = self.validate(c)
        with self.lock:
            items = [x for x in self.all() if x["id"] != c["id"]]
            items.append(c)
            self._write(items)
        return c

    def delete(self, cid: str) -> bool:
        with self.lock:
            items = self.all()
            keep = [x for x in items if x["id"] != cid]
            self._write(keep)
        return len(keep) != len(items)

    @staticmethod
    def is_live(c: dict, today: dt.date | None = None) -> bool:
        if not c.get("active"):
            return False
        if c.get("ends"):
            try:
                return (today or dt.date.today()) <= dt.date.fromisoformat(c["ends"])
            except ValueError:
                return False
        return True

    def live_for(self, streamer: str, today: dt.date | None = None, live_streams: bool = False) -> list[dict]:
        """Running campaigns for a streamer. live_streams=True leaves out campaigns whose brief only accepts
        clips of past videos (e.g. "from the CORE YouTube channel only"), which are clipped with Tools instead."""
        return [c for c in self.all() if self.is_live(c, today) and streamer in c.get("streamers", [])
                and not (live_streams and c.get("past_videos_only"))]

    def prune(self, today: dt.date | None = None) -> list[str]:
        """Delete campaigns whose end date has passed, so finished ones don't clutter the list."""
        today = today or dt.date.today()
        with self.lock:
            items = self.all()
            gone = []
            for c in items:
                try:
                    if c.get("ends") and dt.date.fromisoformat(c["ends"]) < today:
                        gone.append(c["name"])
                except ValueError:
                    pass
            if gone:
                self._write([c for c in items if c["name"] not in gone])
        return gone

    def for_row(self, clip: dict, today: dt.date | None = None) -> list[dict]:
        """The live campaigns a clip goes to: the ones Claude said it meets (stored on the clip when it was
        made); older clips with nothing stored fall back to the streamer's campaign."""
        if (clip.get("kind") or "clip") != "clip":
            return []
        if clip.get("campaign") is None:
            c = self.for_clip(clip["streamer"], today)
            return [c] if c else []
        if clip.get("platform") == "vod":   # past videos: whatever was stored when the clip was made
            live = {c["id"]: c for c in self.all() if self.is_live(c, today)}
        else:
            live = {c["id"]: c for c in self.live_for(clip["streamer"], today, live_streams=True)}
        return [live[i] for i in ids_of(clip["campaign"]) if i in live]

    def for_clip(self, streamer: str, today: dt.date | None = None) -> dict | None:
        """The live campaign this streamer's clips go to (one per clip: briefs want a fresh edit per campaign)."""
        live = [c for c in self.all() if self.is_live(c, today) and streamer in c.get("streamers", [])]
        live.sort(key=lambda c: -(c.get("rate_per_1000") or 0))
        return live[0] if live else None


NEVER_RECORD = ("slots", "casino", "gambling", "poker", "blackjack", "roulette", "stake", "sportsbook")


def _as_list(c) -> list[dict]:
    return [] if not c else (list(c) if isinstance(c, (list, tuple)) else [c])


def campaign_ctx(camps) -> str:
    """What Claude is told about this streamer's live campaigns when picking moments."""
    camps = _as_list(camps)
    if not camps:
        return ""
    lines = ["This streamer has paid campaigns. For each pick, list in \"campaigns\" the id of every campaign whose "
             "brief the moment fully meets (who must be on screen, who must be the main focus, what's banned). "
             "Leave it empty if it meets none: the clip can still post normally. Put any hashtags a brief requires "
             "(for example one for each person featured) in hashtags, and mention who's in it by name in the "
             "caption. Captions must not mislead or claim anything the clip doesn't show."]
    for c in camps:
        brief = c.get("brief") or "(no brief pasted: the streamer's best, most self-explanatory moments)"
        lines.append(f'- id "{c["id"]}" ({c["name"]}): {brief}')
    return "\n".join(lines)


def campaign_records(camps, category: str, title: str) -> bool:
    """A live campaign that pays for any of this streamer's content records outside GTA 6 too, never gambling."""
    if not any(c.get("any_game", True) for c in _as_list(camps)):
        return False
    text = f"{category} {title}".lower()
    return not any(w in text for w in NEVER_RECORD)


def default_campaigns(camps) -> list[dict]:
    """Without Claude to check the brief, only campaigns about this one streamer are assumed to fit
    (group campaigns like CORE need two members on screen, which only Claude can see)."""
    return [c for c in _as_list(camps) if len(c.get("streamers", [])) == 1]


def campaign_caption(base_caption: str, camps, streamer: str = "") -> str:
    """Disclosure first (when a brief asks for one), the streamer's name in the caption, then every brief's
    required text once."""
    camps = _as_list(camps)
    head, _, tags = base_caption.partition("\n\n")
    if streamer and streamer.lower() not in base_caption.lower():
        head = f"{streamer}: {head}"
    for disc in dict.fromkeys(c.get("disclosure", "").strip() for c in camps):
        if disc and not head.lower().startswith(disc.lower()):
            head = f"{disc} {head}"
    extra = []
    for c in camps:
        for t in c.get("tags", "").split():
            if t.lower() not in base_caption.lower() and t.lower() not in (x.lower() for x in extra):
                extra.append(t)
    tail = " ".join(x for x in (" ".join(extra), tags) if x)
    return f"{head}\n\n{tail}".strip()


def ids_of(field) -> list[str]:
    return [x for x in (field or "").split(",") if x]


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
            rows = self.db.all("SELECT clip_id, views FROM posts WHERE platform=? AND ok=1 AND views IS NOT NULL "
                               "AND posted_at<? ORDER BY posted_at", (plat, now - 86400))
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
                             f"warning or restriction, and tell me what it says.")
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
        hours = float(self.cfg.raw.get("money", {}).get("refresh_hours", 6))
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


def campaign_rows(store: CampaignStore, db) -> list[dict]:
    rows = []
    for c in store.all():
        posts = db.all("SELECT p.*, c.hook FROM posts p JOIN clips c ON c.id=p.clip_id WHERE "
                       "instr(','||p.campaign||',', ?)>0 AND p.ok=1 ORDER BY p.posted_at DESC", (f",{c['id']},",))
        views = sum(p["views"] or 0 for p in posts if p.get("submitted_at"))
        est = round(views / 1000 * c["rate_per_1000"], 2) if c["rate_per_1000"] else None
        rows.append({**c, "live": CampaignStore.is_live(c), "posts": len(posts),
                     "submitted": sum(1 for p in posts if p.get("submitted_at")), "submitted_views": views,
                     "estimate": est, "min_reached": (views >= c["min_views"]) if c["min_views"] else None})
    rows.sort(key=lambda r: (not r["live"], r["name"].lower()))
    return rows


def submit_queue(store: CampaignStore, db, now: float | None = None) -> list[dict]:
    """Campaign posts still inside their 30-minute submission window, oldest deadline first."""
    now = now or time.time()
    out = []
    for p in db.all("SELECT p.*, c.hook, c.streamer FROM posts p JOIN clips c ON c.id=p.clip_id "
                    "WHERE p.campaign IS NOT NULL AND p.campaign!='' AND p.ok=1 AND p.submitted_at IS NULL "
                    "AND p.posted_at>? ORDER BY p.posted_at", (now - 6 * 3600,)):
        camps = [store.get(i) or {"name": i, "url": ""} for i in ids_of(p["campaign"])]
        deadline = p["posted_at"] + SUBMIT_WINDOW_MIN * 60
        out.append({**p, "campaigns": [{"name": c["name"], "url": c.get("url", "")} for c in camps],
                    "campaign_name": ", ".join(c["name"] for c in camps),
                    "campaign_url": camps[0].get("url", "") if camps else "", "deadline": deadline,
                    "late": now > deadline})
    return out
