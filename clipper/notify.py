"""Discord (via your bot's REST API, no separate bot host needed) + optional Telegram.

The bot never needs to "be online" in a gateway sense: it sends messages and reads ✅/❌ reactions over
Discord's REST API from inside this process. It will show as offline in the member list; that's normal.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from urllib.parse import quote

import requests

from .config import Config

log = logging.getLogger("notify")
API = "https://discord.com/api/v10"
COLORS = {"ok": 0x2ECC71, "bad": 0xE74C3C}
APPROVE, REJECT = "✅", "❌"


class DiscordBot:
    def __init__(self, token: str):
        self.token = token
        self.h = {"Authorization": f"Bot {token}", "User-Agent": "DiscordBot (blackframe, 3.0)"}
        self._me = None

    def req(self, method, path, *, json_body=None, file: Path | None = None, payload=None, params=None):
        if not self.token:
            return None
        for _ in range(6):
            files = None
            data = None
            if file:
                files = {"files[0]": (file.name, file.open("rb"), "video/mp4")}
                data = {"payload_json": json.dumps(payload or {})}
            r = requests.request(method, API + path, headers=self.h, json=json_body, data=data, files=files,
                                 params=params, timeout=180)
            if r.status_code == 429:
                time.sleep(float(r.json().get("retry_after", 1)) + 0.25)
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"Discord {r.status_code} on {path}: {r.text[:300]}")
            return r.json() if r.content else None
        raise RuntimeError(f"Discord rate-limited on {path}")

    def me(self):
        if self._me is None:
            self._me = self.req("GET", "/users/@me")
        return self._me

    def send(self, channel, content="", embed=None, file: Path | None = None):
        payload = {"content": content, "embeds": [embed] if embed else [],
                   "allowed_mentions": {"parse": ["everyone", "roles", "users"]}}
        if file and file.exists():
            return self.req("POST", f"/channels/{channel}/messages", file=file, payload=payload)
        return self.req("POST", f"/channels/{channel}/messages", json_body=payload)

    def react(self, channel, msg_id, emoji):
        self.req("PUT", f"/channels/{channel}/messages/{msg_id}/reactions/{quote(emoji)}/@me")
        time.sleep(0.4)

    def reactors(self, channel, msg_id, emoji) -> set[str]:
        users = self.req("GET", f"/channels/{channel}/messages/{msg_id}/reactions/{quote(emoji)}",
                         params={"limit": 100}) or []
        return {u["id"] for u in users}


class Notifier:
    def __init__(self, cfg: Config):
        d = cfg["discord"]
        self.bot = DiscordBot(cfg.env("DISCORD_BOT_TOKEN"))
        self.ch_alerts, self.ch_clips, self.ch_posted = d["alerts_channel"], d["clips_channel"], d["posted_channel"]
        self.approvers = {str(x) for x in d.get("approver_user_ids") or []}
        self.tg_token, self.tg_chat = cfg.env("TELEGRAM_BOT_TOKEN"), cfg.env("TELEGRAM_CHAT_ID")
        self._down_until, self._backoff = 0.0, 0.0    # Discord unreachable: wait before trying again

    def _discord_down(self) -> bool:
        return time.time() < getattr(self, "_down_until", 0.0)

    def _net_failed(self, what: str, e: Exception):
        """Network error talking to Discord: back off 1 → 2 → 4 … 15 min and log once per back-off,
        instead of one warning per clip every minute while the internet is down."""
        self._backoff = min(900.0, getattr(self, "_backoff", 0.0) * 2 or 60.0)
        self._down_until = time.time() + self._backoff
        log.warning("Discord unreachable (%s: %s): pausing Discord calls for %.0f s", what, type(e).__name__,
                    self._backoff)

    def _net_ok(self):
        if getattr(self, "_backoff", 0.0):
            log.info("Discord reachable again")
        self._backoff = 0.0

    def _send(self, channel, content="", embed=None, file=None):
        if self._discord_down():
            log.info("Discord down: message not sent (%s)", (content or (embed or {}).get("title") or "")[:80])
            return None
        try:
            msg = self.bot.send(channel, content, {k: v for k, v in (embed or {}).items() if v} or None, file)
            self._net_ok()
            return msg
        except (requests.ConnectionError, requests.Timeout) as e:
            self._net_failed("send", e)
            return None
        except Exception as e:
            log.warning("discord send failed: %s", e)
            return None

    def _telegram(self, text):
        if self.tg_token and self.tg_chat:
            try:
                requests.post(f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                              json={"chat_id": self.tg_chat, "text": text}, timeout=20)
            except Exception as e:
                log.warning("telegram failed: %s", e)

    # ── events ──
    def clip_ready(self, clip: dict, preview: Path, needs_review: bool) -> str | None:
        desc = (f"**Headline:** {clip['hook'] or '(none)'}\n**Score:** {clip['score']:.0f}/100\n"
                f"**Why:** {clip.get('reason', '')}\n**Caption:** {clip['caption']}")
        footer = f"React {APPROVE} to add it to the queue · {REJECT} to bin" if needs_review else "Added to the queue"
        msg = self._send(self.ch_clips, "", {"title": f"🎬 Draft #{clip['id']}", "description": desc[:4000],
                                             "color": COLORS["ok"], "footer": {"text": footer}}, preview)
        if msg and needs_review:
            try:
                self.bot.react(self.ch_clips, msg["id"], APPROVE)
                self.bot.react(self.ch_clips, msg["id"], REJECT)
            except Exception as e:
                log.warning("could not add reactions: %s", e)
        return msg["id"] if msg else None

    def review_decision(self, msg_id: str) -> str | None:
        """'approved' / 'rejected' / None, based on reactions from approved users."""
        if self._discord_down():
            return None
        try:
            bot_id = self.bot.me()["id"]
            for emoji, verdict in ((REJECT, "rejected"), (APPROVE, "approved")):
                users = self.bot.reactors(self.ch_clips, msg_id, emoji) - {bot_id}
                if (users & self.approvers) if self.approvers else users:
                    self._net_ok()
                    return verdict
            self._net_ok()
        except (requests.ConnectionError, requests.Timeout) as e:
            self._net_failed("review check", e)
        except Exception as e:
            log.warning("review check failed for %s: %s", msg_id, e)
        return None

    def ack(self, msg_id: str, text: str):
        self._send(self.ch_clips, text)

    def posted_links(self, title: str, cid: int, links: list[tuple[str, str, bool, str]]):
        lines = [f"{'✅' if ok else '❌'} **{p}**: {url or err}" for p, url, ok, err in links]
        self._send(self.ch_posted, "", {"title": f"📤 #{cid} {title}"[:250], "description": "\n".join(lines)[:4000],
                                        "color": COLORS["ok"] if all(l[2] for l in links) else COLORS["bad"]})
        self._telegram(f"📤 #{cid} {title}\n" + "\n".join(f"{p}: {u or e}" for p, u, ok, e in links))

    def eligible(self, row: dict):
        """A platform's payout programme is now within reach: say so once."""
        self._send(self.ch_posted, " ".join(f"<@{u}>" for u in sorted(self.approvers)), {
            "title": f"🎉 {row['platform'].title()} qualifies for {row['programme']}",
            "description": (f"{row['followers_now']:,} {row['followers_label']} and {row['views_now']:,} "
                            f"{row['views_label']}. Apply in the app now.\n{row['note']}"),
            "color": COLORS["ok"]})

    def error(self, text):
        self._send(self.ch_alerts, "", {"title": "⚠️ Blackframe", "description": text[:4000], "color": COLORS["bad"]})
