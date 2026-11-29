"""Kick official public API live check + Pusher websocket chat reader."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time

import requests

from .base import UA, AppToken, LiveInfo

log = logging.getLogger("kick")

API = "https://api.kick.com/public/v1"
# Kick's public Pusher app (the kick.com web client's own). Kick rotated it in Oct 2026, so the live value is
# asked from Kick on every connect; this is only the fallback.
PUSHER_FALLBACK = ("34bf7a0ff419a2a775b9", "us2")
PUSHER_URL = "wss://ws-{cluster}.pusher.com/app/{key}?protocol=7&client=js&version=8.4.0&flash=false"
_KEY_RE = re.compile(r"^[0-9a-f]{16,32}$")
_CLUSTER_RE = re.compile(r"^[a-z]{2}\d{1,2}$")


def resolve_pusher() -> tuple[str, str]:
    """Ask Kick which Pusher app its chat uses (what kick.com's own client does); fall back if that fails."""
    try:
        r = requests.post("https://web.kick.com/api/v1/realtime/connection",
                          json={"accepted_providers": ["pusher"]},
                          headers={"User-Agent": UA, "Accept": "application/json", "Origin": "https://kick.com"},
                          timeout=15)
        found = {}

        def walk(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if isinstance(v, str):
                        if k.lower() in ("key", "app_key", "appkey") and _KEY_RE.match(v):
                            found.setdefault("key", v)
                        elif k.lower() == "cluster" and _CLUSTER_RE.match(v):
                            found.setdefault("cluster", v)
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(r.json())
        if "key" in found:
            return found["key"], found.get("cluster", "us2")
    except Exception as e:
        log.debug("kick realtime lookup failed: %s", e)
    return PUSHER_FALLBACK


class Kick:
    def __init__(self, client_id: str, client_secret: str):
        self.tok = AppToken("https://id.kick.com/oauth/token", client_id, client_secret) if client_id else None
        self._chatroom_cache: dict[str, int] = {}

    def check(self, slug: str) -> LiveInfo | None:
        if not self.tok or not slug:
            return None
        r = requests.get(f"{API}/channels", params={"slug": slug},
                         headers={"Authorization": f"Bearer {self.tok.get()}", "Accept": "application/json"},
                         timeout=20)
        r.raise_for_status()
        data = r.json().get("data") or []
        if not data:
            return None
        ch = data[0]
        stream = ch.get("stream") or {}
        if not stream.get("is_live"):
            return None
        return LiveInfo(
            platform="kick", handle=slug, url=f"https://kick.com/{slug}",
            title=ch.get("stream_title", ""), category=(ch.get("category") or {}).get("name", ""),
            stream_id=str(stream.get("start_time", "")), viewers=stream.get("viewer_count", 0),
            thumbnail=stream.get("thumbnail", ""),
            extra={"broadcaster_user_id": ch.get("broadcaster_user_id")})

    def chatroom_id(self, slug: str, fallback: int | None = None) -> int | None:
        """Chatroom id lives on Kick's website API (behind Cloudflare). Best-effort, cached."""
        if slug in self._chatroom_cache:
            return self._chatroom_cache[slug]
        try:
            r = requests.get(f"https://kick.com/api/v2/channels/{slug}",
                             headers={"User-Agent": UA, "Accept": "application/json"}, timeout=15)
            cid = r.json()["chatroom"]["id"]
            self._chatroom_cache[slug] = cid
            return cid
        except Exception as e:
            log.warning("could not fetch Kick chatroom id for %s (%s) — chat signal disabled unless "
                        "kick_chatroom_id is set in config", slug, e)
            return fallback


class KickChat(threading.Thread):
    def __init__(self, chatroom_id: int, on_msg):
        super().__init__(daemon=True, name=f"kick-chat-{chatroom_id}")
        self.room, self.on_msg, self.stop_evt = chatroom_id, on_msg, threading.Event()

    def run(self):
        asyncio.run(self._main())

    async def _main(self):
        import websockets
        backoff, last_warn = 5, 0.0
        while not self.stop_evt.is_set():
            key, cluster = resolve_pusher()
            try:
                async with websockets.connect(PUSHER_URL.format(key=key, cluster=cluster), ping_interval=60,
                                              origin="https://kick.com") as ws:
                    await ws.send(json.dumps({"event": "pusher:subscribe",
                                              "data": {"auth": "", "channel": f"chatrooms.{self.room}.v2"}}))
                    while not self.stop_evt.is_set():
                        raw = await asyncio.wait_for(ws.recv(), timeout=180)
                        m = json.loads(raw)
                        if m.get("event") == "pusher:error":
                            raise ConnectionError(f"pusher error {m.get('data')}")
                        if m.get("event") == "pusher_internal:subscription_succeeded":
                            backoff = 5
                            log.info("kick chat %s connected (app %s, %s)", self.room, key, cluster)
                        if m.get("event") == "pusher:ping":
                            await ws.send(json.dumps({"event": "pusher:pong", "data": {}}))
                        elif "ChatMessage" in m.get("event", ""):
                            d = json.loads(m["data"])
                            self.on_msg(time.time(), (d.get("sender") or {}).get("username", ""),
                                        d.get("content", ""))
            except Exception as e:
                if time.time() - last_warn > 300:      # one warning per 5 min, not one per retry
                    log.warning("kick chat %s dropped: %s (retrying in %ss)", self.room, str(e)[:160], backoff)
                    last_warn = time.time()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)

    def stop(self):
        self.stop_evt.set()
