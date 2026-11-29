"""Channel watcher: campaigns whose brief only accepts clips of a channel's videos (e.g. "from the CORE YouTube
channel only") name that channel in the campaign. Every 30 minutes this checks the channel's newest uploads and
clips each new one automatically, the same as Tools → Clip a past stream, so the clips simply arrive in Review."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path

import requests

log = logging.getLogger("watcher")
API = "https://www.googleapis.com/youtube/v3"
MAX_VIDEO_S = 3 * 3600          # skip anything longer (full-day stream archives)
CATCH_UP_S = 3 * 86400          # first look at a channel: clip uploads from the last 3 days, not the back catalogue
MAX_TRIES = 3                   # a video whose clipping fails is tried again on later checks, up to this often


def channel_ref(text: str) -> dict:
    """A channel link, @handle or UC… id → the YouTube API parameter that finds it."""
    t = (text or "").strip()
    m = re.search(r"(UC[\w-]{22})", t)
    if m:
        return {"id": m.group(1)}
    m = re.search(r"@([\w.\-]+)", t)
    if m:
        return {"forHandle": "@" + m.group(1)}
    return {"forHandle": "@" + t.strip("/").split("/")[-1]} if t else {}


def iso_seconds(d: str) -> int:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return 0
    dd, h, mi, s = (int(x or 0) for x in m.groups())
    return dd * 86400 + h * 3600 + mi * 60 + s


class YouTubeUploads:
    def __init__(self, key: str):
        self.key = key

    def _get(self, path, **params):
        r = requests.get(f"{API}/{path}", params={**params, "key": self.key}, timeout=20)
        r.raise_for_status()
        return r.json()

    def latest(self, channel: str, n: int = 8) -> list[dict]:
        """Newest uploads: [{id, url, title, published (epoch), seconds}]"""
        ch = self._get("channels", part="contentDetails,snippet", **channel_ref(channel)).get("items") or []
        if not ch:
            raise ValueError(f"YouTube channel {channel!r} not found")
        uploads = ch[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        self.channel_title = (ch[0].get("snippet") or {}).get("title", "")
        items = self._get("playlistItems", part="contentDetails", playlistId=uploads, maxResults=n).get("items", [])
        ids = [i["contentDetails"]["videoId"] for i in items]
        if not ids:
            return []
        vids = self._get("videos", part="snippet,contentDetails,liveStreamingDetails", id=",".join(ids))["items"]
        out = []
        for v in vids:
            if v["snippet"].get("liveBroadcastContent") in ("live", "upcoming"):
                continue                                   # wait until the stream is over and archived
            pub = time.mktime(time.strptime(v["snippet"]["publishedAt"][:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
            out.append({"id": v["id"], "url": f"https://www.youtube.com/watch?v={v['id']}",
                        "title": v["snippet"]["title"], "description": v["snippet"].get("description", ""),
                        "published": pub,
                        "seconds": iso_seconds(v["contentDetails"].get("duration", ""))})
        return sorted(out, key=lambda x: x["published"])


class ChannelWatcher(threading.Thread):
    def __init__(self, app, jobs, uploads: YouTubeUploads | None = None, every_s: int = 1800):
        super().__init__(daemon=True, name="channel-watcher")
        self.app, self.jobs, self.every = app, jobs, every_s
        self.yt = uploads or YouTubeUploads(app.cfg.env("YOUTUBE_API_KEY"))
        self.path = app.cfg.data_dir / "channel_seen.json"
        self.stop_evt = threading.Event()

    def seen(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return {}

    def _save(self, s):
        self.path.write_text(json.dumps(s, indent=1))

    def _settle(self, seen: dict):
        """Move finished jobs on: a video that clipped is done; one that failed is tried again later."""
        jobs = getattr(self.jobs, "jobs", {})
        for state in seen.values():
            for vid in state.pop("retry", []) + state.pop("rerun", []):   # marked to clip again by hand
                state["done"] = [v for v in state["done"] if v != vid]
                state.setdefault("tries", {}).pop(vid, None)
                state.get("pending", {}).pop(vid, None)
            for vid, jid in list(state.get("pending", {}).items()):
                job = jobs.get(jid)
                status = getattr(job, "status", "lost") if job else "lost"
                if status == "running":
                    continue
                if status == "lost" and self._was_processed(vid):
                    status = "done"   # the clipper restarted mid-way or after: never clip the same video twice
                state["pending"].pop(vid)
                if status == "done":
                    state["done"] = (state["done"] + [vid])[-200:]
                else:
                    tries = state.setdefault("tries", {})
                    tries[vid] = tries.get(vid, 0) + 1
                    log.warning("clipping %s failed (try %d of %d)", vid, tries[vid], MAX_TRIES)
                    if tries[vid] >= MAX_TRIES:
                        state["done"] = (state["done"] + [vid])[-200:]
                        self.app.n.error(f"Couldn't clip the YouTube video {vid} after {MAX_TRIES} tries. "
                                         f"See the Tools tab's job list for why.")

    def _was_processed(self, vid: str) -> bool:
        """A job lost to a restart counts as done once it has started on the video, so its clips never repeat."""
        rows = self.app.db.all("SELECT id FROM sessions WHERE platform='vod' AND stream_id LIKE ?", (f"%{vid}%",))
        return bool(rows)

    def tick(self) -> list[str]:
        """Start a clipping job for the oldest new upload on any watched channel. Returns the urls started."""
        started = []
        seen = self.seen()
        self._settle(seen)
        self._save(seen)
        if any(j["kind"] == "analyze" and j["status"] == "running" for j in self.jobs.list()):
            return started                                  # one video at a time; next tick picks up the rest
        if self.app.disk_too_low():
            return started
        now = time.time()
        for c in self.app.campaigns.all():
            chan = (c.get("source_channel") or "").strip()
            if not chan or not self.app.campaigns.is_live(c):
                continue
            streamer = next((n for n in c.get("streamers", []) if any(s.name == n for s in self.app.cfg.streamers)),
                            None)
            if not streamer:
                continue
            try:
                vids = self.yt.latest(chan)
            except Exception as e:
                log.warning("can't read %s for %s: %s", chan, c["name"], e)
                continue
            state = seen.setdefault(chan, {"since": now - CATCH_UP_S, "done": []})
            state.setdefault("pending", {})
            for v in vids:
                if v["id"] in state["done"] or v["id"] in state["pending"] or v["published"] < state["since"]:
                    continue
                if not 30 <= v["seconds"] <= MAX_VIDEO_S:
                    log.info("skipping %s (%ss long)", v["url"], v["seconds"])
                    state["done"] = (state["done"] + [v["id"]])[-200:]
                    continue
                log.info("new upload on %s for %s: %s", chan, c["name"], v["title"])
                who = getattr(self.yt, "channel_title", "") or streamer
                job = self.jobs.start("analyze", f"{c['name']}: {v['title'][:50]}", self.jobs.analyze_source,
                                      v["url"], who, "", "", True, c["id"],
                                      f'This video is "{v["title"]}" from the YouTube channel "{who}" ({chan}), '
                                      f'the source the campaign "{c["name"]}" requires, so every clip of it goes to '
                                      f'that campaign. "{who}" is a group channel: work out who is in each moment '
                                      f'from the transcript and this description, never from the channel name. '
                                      f'The video\'s description: """{(v.get("description") or "(none)")[:1500]}"""')
                state["pending"][v["id"]] = getattr(job, "id", None)
                started.append(v["url"])
                self._save(seen)
                return started                              # one at a time
        self._save(seen)
        return started

    def run(self):
        self.stop_evt.wait(90)
        while not self.stop_evt.is_set():
            try:
                self.tick()
            except Exception as e:
                log.exception("channel watcher: %s", e)
            self.stop_evt.wait(self.every)

    def stop(self):
        self.stop_evt.set()
