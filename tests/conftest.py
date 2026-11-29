"""Shared fixtures for the testing pyramid.

Layers (folder = marker):  unit/  →  integration/  →  e2e/  →  live/
Everything except live/ runs offline: the network is blocked and every external service is a fake, so the
suite can never post to a real account or spend API credit by accident.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SECRET_VARS = ["POST_FOR_ME_API_KEY", "TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET", "KICK_CLIENT_ID",
               "KICK_CLIENT_SECRET", "YOUTUBE_API_KEY", "ANTHROPIC_API_KEY", "DISCORD_BOT_TOKEN",
               "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TWITCH_OAUTH_TOKEN"]


def pytest_collection_modifyitems(items):
    for it in items:
        layer = Path(str(it.fspath)).parent.name
        if layer in ("unit", "integration", "e2e", "live"):
            it.add_marker(getattr(pytest.mark, layer))


@pytest.fixture(autouse=True)
def offline(request, monkeypatch):
    """Non-live tests: no secrets, no network."""
    if request.node.get_closest_marker("live"):
        return
    for v in SECRET_VARS:
        monkeypatch.delenv(v, raising=False)

    def blocked(self, method, url, *a, **k):
        raise RuntimeError(f"network blocked in offline tests: {method} {url}")
    monkeypatch.setattr(requests.sessions.Session, "request", blocked)


@pytest.fixture
def cfg(tmp_path):
    from clipper.config import Config
    c = Config(ROOT / "config.yaml", data_dir=tmp_path / "data", load_env=False)
    c.raw["analysis"]["llm"]["use_frames"] = False
    return c


class FakeNotifier:
    """Stands in for Discord: records every call."""

    def __init__(self):
        self.calls, self.verdicts, self.msg = [], {}, 1000

    def __getattr__(self, name):
        def rec(*a, **k):
            self.calls.append((name, a))
        return rec

    def clip_ready(self, clip, preview, needs_review):
        self.calls.append(("clip_ready", (clip["id"], needs_review)))
        self.msg += 1
        return str(self.msg)

    def review_decision(self, msg_id):
        return self.verdicts.get(str(msg_id))

    def names(self):
        return [c[0] for c in self.calls]


class FakePFM:
    """Stands in for Post for Me."""

    def __init__(self, accounts=None, succeed=True):
        self.accts = accounts or [{"id": "spc_tt", "platform": "tiktok", "username": "bf", "status": "connected"},
                                  {"id": "spc_ig", "platform": "instagram", "username": "bf", "status": "connected"},
                                  {"id": "spc_yt", "platform": "youtube", "username": "bf", "status": "connected"},
                                  {"id": "spc_x", "platform": "x", "username": "bf", "status": "connected"}]
        self.succeed, self.uploads, self.posts = succeed, [], []
        self.feeds: dict[str, list[dict] | Exception] = {}   # account id -> feed items (or an error to raise)

    def accounts(self, platform=None):
        return [a for a in self.accts if platform in (None, a["platform"])]

    def upload(self, f):
        assert Path(f).exists() and Path(f).stat().st_size > 0
        self.uploads.append(Path(f))
        return f"https://media.example/{Path(f).name}"

    def create_post(self, caption, media, ids, confs, external_id):
        self.posts.append({"caption": caption, "media": media, "ids": ids, "confs": confs, "ext": external_id})
        return f"sp_{len(self.posts)}"

    def feed(self, account_id, cursor=None, limit=50):
        f = self.feeds.get(account_id, [])
        if isinstance(f, Exception):
            raise f
        return {"data": f, "meta": {"next_cursor": None}}

    def results(self, post_id):
        p = self.posts[int(post_id.split("_")[1]) - 1]
        return [{"social_account_id": i, "success": self.succeed,
                 "platform_data": {"url": f"https://social.example/{i}/{post_id}"} if self.succeed else {},
                 "error": None if self.succeed else "rejected"} for i in p["ids"]]


@pytest.fixture
def notifier():
    return FakeNotifier()


@pytest.fixture
def pfm():
    return FakePFM()


def make_video(path: Path, seconds: int = 90, burst=(50, 53), size="640x360"):
    """Quiet talking-level tone with one loud burst: the 'moment' the analyser must find."""
    expr = (f"0.03*sin(2*PI*220*t)*(0.6+0.4*sin(2*PI*0.5*t))"
            f"+if(between(t,{burst[0]},{burst[1]}),0.9*sin(2*PI*660*t),0)")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30:duration={seconds}",
                    "-f", "lavfi", "-i", f"aevalsrc='{expr}':s=44100:d={seconds}", "-shortest",
                    *(["-c:v", "libx264", "-preset", "ultrafast"] if "libx264" in _encoders()
                      else ["-c:v", "h264_videotoolbox", "-b:v", "2M"]),
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", str(path)],
                   check=True)
    return path


def _encoders():
    return subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout


@pytest.fixture(scope="session")
def sample_video(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    return make_video(tmp_path_factory.mktemp("media") / "stream.mp4")


@pytest.fixture
def fake_words():
    def make(t0, text="no way bro the cops just flipped my car chat clip that"):
        return [{"w": w, "s": round(t0 + i * 0.45, 2), "e": round(t0 + i * 0.45 + 0.35, 2)}
                for i, w in enumerate(text.split())]
    return make
