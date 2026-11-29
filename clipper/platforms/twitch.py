"""Twitch Helix live check + anonymous IRC chat reader."""
from __future__ import annotations

import logging
import random
import socket
import threading
import time

import requests

from .base import AppToken, LiveInfo

log = logging.getLogger("twitch")


class Twitch:
    def __init__(self, client_id: str, client_secret: str):
        self.cid = client_id
        self.tok = AppToken("https://id.twitch.tv/oauth2/token", client_id, client_secret) if client_id else None

    def check_many(self, logins: list[str]) -> dict[str, LiveInfo]:
        """One request for every Twitch login we watch."""
        if not self.tok or not logins:
            return {}
        r = requests.get("https://api.twitch.tv/helix/streams",
                         params=[("user_login", l) for l in logins],
                         headers={"Client-Id": self.cid, "Authorization": f"Bearer {self.tok.get()}"},
                         timeout=20)
        r.raise_for_status()
        out = {}
        for s in r.json().get("data", []):
            if s.get("type") != "live":
                continue
            login = s["user_login"].lower()
            out[login] = LiveInfo(
                platform="twitch", handle=login, url=f"https://www.twitch.tv/{login}",
                title=s.get("title", ""), category=s.get("game_name", ""), stream_id=s["id"],
                viewers=s.get("viewer_count", 0),
                thumbnail=s.get("thumbnail_url", "").replace("{width}", "640").replace("{height}", "360"))
        return out


class TwitchChat(threading.Thread):
    """Read-only chat via anonymous IRC login (no token needed)."""

    def __init__(self, login: str, on_msg):
        super().__init__(daemon=True, name=f"twitch-chat-{login}")
        self.login, self.on_msg, self.stop_evt = login.lower(), on_msg, threading.Event()

    def run(self):
        while not self.stop_evt.is_set():
            try:
                self._loop()
            except Exception as e:  # reconnect forever
                log.warning("chat %s dropped: %s", self.login, e)
                time.sleep(5)

    def _loop(self):
        s = socket.create_connection(("irc.chat.twitch.tv", 6667), timeout=300)
        nick = f"justinfan{random.randint(10000, 99999)}"
        s.sendall(f"PASS SCHMOOPIIE\r\nNICK {nick}\r\nJOIN #{self.login}\r\n".encode())
        buf = ""
        while not self.stop_evt.is_set():
            data = s.recv(4096).decode("utf-8", "ignore")
            if not data:
                raise ConnectionError("socket closed")
            buf += data
            *lines, buf = buf.split("\r\n")
            for line in lines:
                if line.startswith("PING"):
                    s.sendall(b"PONG :tmi.twitch.tv\r\n")
                elif " PRIVMSG " in line:
                    text = line.split(" :", 1)[-1] if line.count(" :") else ""
                    user = line[1:line.find("!")] if "!" in line else ""
                    self.on_msg(time.time(), user, text)
        s.close()

    def stop(self):
        self.stop_evt.set()
