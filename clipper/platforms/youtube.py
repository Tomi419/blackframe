"""YouTube live check (quota-free /live page probe + 1-unit API confirm) and live chat poller."""
from __future__ import annotations

import logging
import re
import threading
import time

import requests

from .base import UA, LiveInfo

log = logging.getLogger("youtube")
API = "https://www.googleapis.com/youtube/v3"


class YouTube:
    def __init__(self, api_key: str):
        self.key = api_key
        self._ids: dict[str, str] = {}

    def channel_id(self, handle: str) -> str:
        if handle.startswith("UC"):
            return handle
        if handle in self._ids:
            return self._ids[handle]
        r = requests.get(f"{API}/channels", params={"part": "id", "forHandle": handle, "key": self.key},
                         timeout=20)
        r.raise_for_status()
        cid = r.json()["items"][0]["id"]
        self._ids[handle] = cid
        return cid

    # How often to ask the API directly when the free /live probe finds nothing. The probe can miss a live
    # stream (UK/EU consent page, page layout changes): that's how a 52-hour iShowSpeed GTA 6 stream was missed
    # in Nov 2026. The fallback costs 2 quota units, so every 5 minutes is about 600 units a day per channel.
    API_FALLBACK_S = 300

    def _probe(self, cid: str) -> str | None:
        """Quota-free: /channel/<id>/live shows the live watch page while live. Returns the video id or None."""
        html = requests.get(f"https://www.youtube.com/channel/{cid}/live",
                            headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                            # SOCS skips the cookie-consent page YouTube shows in the UK/EU; CONSENT is the old one
                            cookies={"CONSENT": "YES+1", "SOCS": "CAI"}, timeout=20).text
        m = (re.search(r'<link rel="canonical" href="https://www\.youtube\.com/watch\?v=([\w-]{11})"', html)
             or re.search(r'<meta property="og:url" content="https://www\.youtube\.com/watch\?v=([\w-]{11})"',
                          html))
        if not m or ('"isLiveNow":true' not in html and '"isLive":true' not in html):
            return None
        return m.group(1)

    def _api_live_video(self, cid: str) -> str | None:
        """2 quota units: the newest uploads include a stream while it's live; return it if it hasn't ended."""
        r = requests.get(f"{API}/playlistItems", params={"part": "contentDetails", "maxResults": 5,
                                                          "playlistId": "UU" + cid[2:], "key": self.key},
                         timeout=20)
        r.raise_for_status()
        ids = [i["contentDetails"]["videoId"] for i in r.json().get("items", [])]
        if not ids:
            return None
        r = requests.get(f"{API}/videos", params={"part": "liveStreamingDetails", "id": ",".join(ids),
                                                  "key": self.key}, timeout=20)
        r.raise_for_status()
        for it in r.json().get("items", []):
            lsd = it.get("liveStreamingDetails") or {}
            if lsd.get("actualStartTime") and not lsd.get("actualEndTime"):
                return it["id"]
        return None

    def check(self, handle: str) -> LiveInfo | None:
        if not handle or not self.key:
            return None
        cid = self.channel_id(handle)
        vid = self._probe(cid)
        if not vid:
            cache = self.__dict__.setdefault("_api_cache", {})      # cid -> (checked_at, LiveInfo | None)
            at, info = cache.get(cid, (0.0, None))
            if time.time() - at < self.API_FALLBACK_S:
                return info                      # the last API answer (live or not) holds for 5 minutes
            vid = self._api_live_video(cid)
            info = self._confirm(handle, vid) if vid else None
            cache[cid] = (time.time(), info)
            if info:
                log.info("YouTube %s is live (%s): found through the API, the /live page probe missed it",
                         handle, vid)
            return info
        return self._confirm(handle, vid)

    def _confirm(self, handle: str, vid: str) -> LiveInfo | None:
        """Title, viewers and chat id for a live video, None if it isn't live (1 quota unit)."""
        r = requests.get(f"{API}/videos", params={"part": "snippet,liveStreamingDetails", "id": vid,
                                                  "key": self.key}, timeout=20)
        r.raise_for_status()
        items = r.json().get("items", [])
        if not items:
            return None
        it = items[0]
        lsd = it.get("liveStreamingDetails", {})
        if not lsd.get("actualStartTime") or lsd.get("actualEndTime"):
            return None
        return LiveInfo(platform="youtube", handle=handle, url=f"https://www.youtube.com/watch?v={vid}",
                        title=it["snippet"]["title"], category="", stream_id=vid,
                        viewers=int(lsd.get("concurrentViewers", 0) or 0),
                        thumbnail=it["snippet"].get("thumbnails", {}).get("high", {}).get("url", ""),
                        extra={"live_chat_id": lsd.get("activeLiveChatId", "")})


class YouTubeChat(threading.Thread):
    """Polls liveChatMessages. Costs API quota, so the interval is floored at `min_interval`."""

    def __init__(self, api_key: str, live_chat_id: str, on_msg, min_interval: float = 20.0):
        super().__init__(daemon=True, name="yt-chat")
        self.key, self.chat, self.on_msg = api_key, live_chat_id, on_msg
        self.min_interval, self.stop_evt = min_interval, threading.Event()

    def run(self):
        page = None
        while not self.stop_evt.is_set() and self.chat:
            try:
                p = {"liveChatId": self.chat, "part": "snippet,authorDetails", "maxResults": 2000,
                     "key": self.key}
                if page:
                    p["pageToken"] = page
                j = requests.get(f"{API}/liveChat/messages", params=p, timeout=20).json()
                if "error" in j:
                    log.warning("yt chat error: %s", j["error"].get("message"))
                    time.sleep(60)
                    continue
                page = j.get("nextPageToken")
                for m in j.get("items", []):
                    sn = m["snippet"]
                    ts = _iso(sn.get("publishedAt"))
                    self.on_msg(ts, m["authorDetails"].get("displayName", ""), sn.get("displayMessage", ""))
                wait = max(self.min_interval, j.get("pollingIntervalMillis", 5000) / 1000)
                self.stop_evt.wait(wait)
            except Exception as e:
                log.warning("yt chat poll failed: %s", e)
                self.stop_evt.wait(30)

    def stop(self):
        self.stop_evt.set()


def _iso(s):
    from datetime import datetime
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return time.time()
