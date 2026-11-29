from __future__ import annotations

import time
from dataclasses import dataclass, field

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")


@dataclass
class LiveInfo:
    platform: str          # twitch | kick | youtube
    handle: str            # login / slug / channel id
    url: str               # what streamlink records
    title: str = ""
    category: str = ""
    stream_id: str = ""
    viewers: int = 0
    thumbnail: str = ""
    extra: dict = field(default_factory=dict)   # chatroom ids, live chat id, etc.


class AppToken:
    """Client-credentials token cache, refreshed 5 min before expiry."""

    def __init__(self, url: str, client_id: str, client_secret: str):
        self.url, self.cid, self.secret = url, client_id, client_secret
        self.token, self.exp = "", 0.0

    def get(self) -> str:
        if self.token and time.time() < self.exp - 300:
            return self.token
        r = requests.post(self.url, data={"client_id": self.cid, "client_secret": self.secret,
                                          "grant_type": "client_credentials"}, timeout=20)
        r.raise_for_status()
        j = r.json()
        self.token = j["access_token"]
        self.exp = time.time() + int(j.get("expires_in", 3600))
        return self.token
