"""The whole transcript, end to end, on a simulated live stream:

go live → Discord alert → Streamlink-style recording in chunks → moment found (with build-up) → 9:16 clip →
sent for review → approved in the dashboard → posted to TikTok/IG/YouTube → links reported → stream ends.
Outside services (Twitch API, Discord, Post for Me, Claude) are fakes; ffmpeg, SQLite, HTTP and threads are real.
"""
import json
import subprocess
import time
import urllib.request

import pytest

import clipper.analyze as an
from clipper.app import App
from clipper.gui import start_gui
from clipper.platforms.base import LiveInfo
from clipper.poster import Poster


class FakeTwitch:
    def __init__(self):
        self.live = {}

    def check_many(self, logins):
        return dict(self.live)


class Nobody:
    def check(self, h):
        return None


def wait_for(pred, timeout, what):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.25)
    raise AssertionError(f"timed out waiting for {what}")


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"X-Clipper": "1", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


@pytest.fixture
def e2e_cfg(cfg, monkeypatch, fake_words):
    cfg.raw["recorder"].update(segment_seconds=30, min_segment_bytes=10_000, min_tail_bytes=10_000)
    cfg.raw["analysis"]["llm"]["enabled"] = False            # heuristic picker (Claude is covered by live tests)
    cfg.raw["analysis"]["sound_classifier"] = False
    cfg.raw["render"]["preset"] = "ultrafast"
    monkeypatch.setattr(an, "transcribe", lambda audio, t0, a: fake_words(t0 + 26))
    return cfg


def test_full_pipeline_live_to_posted(e2e_cfg, notifier, pfm, sample_video):
    tw = FakeTwitch()
    app = App(e2e_cfg, twitch=tw, kick=Nobody(), youtube=Nobody(), notifier=notifier, start_chat=False)
    app.source_cmd_for = lambda info: ["ffmpeg", "-v", "error", "-i", str(sample_video), "-c", "copy",
                                       "-f", "mpegts", "pipe:1"]
    app.start_background(gui=False, poster=False, maintenance=False)
    srv = start_gui(app, "127.0.0.1", 0)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    poster = Poster(e2e_cfg, app.db, notifier)
    poster.api, poster.result_poll_s, poster.tick_s = pfm, 0.05, 0.3
    app.poster = poster
    poster.start()
    try:
        # 1-2: Kai goes live on GTA 6 → alert + recording
        tw.live["kaicenat"] = LiveInfo("twitch", "kaicenat", "https://www.twitch.tv/kaicenat", "GTA 6 DAY 1",
                                       "Grand Theft Auto VI", "s1", 250000)
        app.poll()
        assert notifier.names()[0] == "went_live"
        sess = app.sessions["kaicenat"]
        assert sess.recorder and sess.recorder.is_alive()

        # 3-6: chunks recorded → moment found → clip rendered → sent for review
        clip = wait_for(lambda: (app.db.all("SELECT * FROM clips WHERE status='pending_review' AND discord_msg_id IS NOT NULL") or [None])[0],
                        240, "a clip to reach review")
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=width,height", "-of", "csv=p=0", clip["file"]],
                             capture_output=True, text=True).stdout.strip()
        assert out == "1080,1920"
        assert ("clip_ready", (clip["id"], True)) in notifier.calls
        assert clip["discord_msg_id"]
        state = json.loads(urllib.request.urlopen(base + "/api/state", timeout=10).read())
        kai = next(s for s in state["streamers"] if s["name"] == "Kai Cenat")
        assert kai["live"] and kai["is_gta"]

        # 6: approve in the dashboard → 7: posted everywhere, links reported
        post(base + f"/api/clips/{clip['id']}/approve", {})
        wait_for(lambda: "posted_links" in notifier.names(), 30, "links to be posted")
        assert app.db.clip(clip["id"])["status"] == "posted"
        assert pfm.posts[0]["ids"] == ["spc_tt", "spc_ig", "spc_yt", "spc_x"]
        assert "#kaicenat" in pfm.posts[0]["caption"] and "#gta6" in pfm.posts[0]["caption"]

        # stream ends → recorder stops, session closed, alert sent
        tw.live.clear()
        for _ in range(3):
            app.poll()
        assert "went_offline" in notifier.names()
        wait_for(lambda: not sess.recorder.is_alive(), 30, "recorder to stop")
        order = [n for n in notifier.names() if n in ("went_live", "clip_ready", "posted_links", "went_offline")]
        assert order.index("went_live") < order.index("clip_ready") < order.index("posted_links") < \
            order.index("went_offline")
    finally:
        poster.stop()
        srv.shutdown()
        for s in list(app.sessions.values()):
            s.end()
