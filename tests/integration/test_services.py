"""App state machine, posting flow and the dashboard over real HTTP (outside services faked)."""
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from clipper.app import App
from clipper.gui import start_gui
from clipper.platforms.base import LiveInfo
from clipper.poster import Poster


class FakeTwitch:
    def __init__(self):
        self.live = {}

    def check_many(self, logins):
        return {k: v for k, v in self.live.items() if k in logins}


class FakeOther:
    def __init__(self):
        self.live = {}

    def check(self, handle):
        return self.live.get(handle)

    def chatroom_id(self, *a):
        return None


@pytest.fixture
def app(cfg, notifier):
    a = App(cfg, twitch=FakeTwitch(), kick=FakeOther(), youtube=FakeOther(), notifier=notifier, start_chat=False)
    a.recording = []
    import clipper.app as appmod
    a._orig_start, a._orig_stop = appmod.Session.start_recording, appmod.Session.stop_recording
    appmod.Session.start_recording = lambda self: a.recording.append(("start", self.s.name))
    appmod.Session.stop_recording = lambda self: a.recording.append(("stop", self.s.name))
    yield a
    appmod.Session.start_recording, appmod.Session.stop_recording = a._orig_start, a._orig_stop


def kai(cat="Grand Theft Auto VI", title="GTA 6 DAY 1"):
    return LiveInfo("twitch", "kaicenat", "https://www.twitch.tv/kaicenat", title=title, category=cat, viewers=1)


def test_live_game_switch_and_offline_flow(app, notifier):
    app.twitch.live["kaicenat"] = kai("Just Chatting", "waking up")
    app.poll()
    assert "went_live" in notifier.names() and app.recording == []          # live, but not GTA 6 yet
    app.twitch.live["kaicenat"] = kai()
    app.poll()
    assert "switched_game" in notifier.names() and app.recording == [("start", "Kai Cenat")]
    snap = {s["name"]: s for s in app.snapshot()["streamers"]}
    assert snap["Kai Cenat"]["live"] and snap["Kai Cenat"]["is_gta"]
    app.twitch.live.clear()
    app.poll(); app.poll()
    assert "went_offline" not in notifier.names()                            # 2 misses: maybe API flap
    app.poll()
    assert "went_offline" in notifier.names() and "kaicenat" not in app.sessions
    assert app.db.all("SELECT ended_at FROM sessions")[0]["ended_at"]


def test_kick_and_youtube_streamers_detected(app, notifier):
    app.kick.live["adinross"] = LiveInfo("kick", "adinross", "https://kick.com/adinross", "GTA 6", "Grand Theft Auto VI")
    app.yt.live["@IShowSpeed"] = LiveInfo("youtube", "@IShowSpeed", "https://youtu.be/x", "SPEED PLAYS GTA 6")
    app.poll()
    assert set(app.sessions) == {"adinross", "ishowspeed"} and len(app.recording) == 2


def test_paused_streamer_is_not_watched(app, cfg, notifier):
    cfg.update_settings({"streamers.enabled": {"Kai Cenat": False}})
    app.twitch.live["kaicenat"] = kai()
    app.poll()
    assert app.sessions == {} and notifier.names() == []


def test_approved_clip_is_posted_and_links_reported(cfg, notifier, pfm, tmp_path):
    from clipper.db import DB
    db = DB(cfg.data_dir / "clipper.db")
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 2048)
    cid = db.add_clip(streamer="Kai Cenat", file=str(f), preview=str(f), score=88, hook="HOOK", caption="cap",
                      hashtags=["#gta6"], yt_title="Kai vs cops", status="approved")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = pfm, 0.01
    p.load_accounts()
    p.tick()
    deadline = time.time() + 5
    while "posted_links" not in notifier.names() and time.time() < deadline:
        time.sleep(0.05)
    assert db.clip(cid)["status"] == "posted" and pfm.uploads == [f]
    links = next(c[1][1] for c in notifier.calls if c[0] == "posted_links")
    assert len(links) == 4 and all(ok and url.startswith("https://social.example") for _, url, ok, _ in links)
    assert {r["url"] for r in db.all("SELECT url FROM posts WHERE clip_id=?", (cid,))} == {l[1] for l in links}


def test_failed_platform_is_reported_not_hidden(cfg, notifier, pfm, tmp_path):
    from clipper.db import DB
    pfm.succeed = False
    db = DB(cfg.data_dir / "clipper.db")
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 2048)
    db.add_clip(streamer="K", file=str(f), preview=str(f), score=88, hook="H", caption="c", hashtags=[],
                status="approved")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = pfm, 0.01
    p.load_accounts()
    p.tick()
    deadline = time.time() + 5
    while "posted_links" not in notifier.names() and time.time() < deadline:
        time.sleep(0.05)
    links = next(c[1][1] for c in notifier.calls if c[0] == "posted_links")
    assert links and not any(ok for _, _, ok, _ in links)


# ── dashboard over HTTP ──
@pytest.fixture
def gui(app, tmp_path):
    srv = start_gui(app, "127.0.0.1", 0)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield app, base
    srv.shutdown()


def http(url, body=None, headers=None, method=None):
    h = {"X-Clipper": "1", "Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=h,
                                 method=method or ("POST" if body is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def test_dashboard_page_and_state(gui):
    app, base = gui
    code, _, html = http(base + "/")
    assert code == 200 and b"GTA 6 Clipper" in html
    code, _, body = http(base + "/api/state")
    st = json.loads(body)
    assert code == 200 and {s["name"] for s in st["streamers"]} == {"iShowSpeed", "Kai Cenat", "Adin Ross", "StableRonaldo", "Lacy", "JasonTheWeen", "Marlon"}
    assert st["mode"] == "review"


def test_dashboard_blocks_cross_site_and_foreign_hosts(gui):
    app, base = gui
    cid = app.db.add_clip(streamer="K", status="pending_review", hook="h")
    code, _, _ = http(base + f"/api/clips/{cid}/approve", {}, headers={"X-Clipper": ""})
    assert code == 403
    code, _, _ = http(base + "/api/state", headers={"Host": "evil.example"})
    assert code == 403
    assert app.db.clip(cid)["status"] == "pending_review"


def test_dashboard_review_flow(gui):
    app, base = gui
    cid = app.db.add_clip(streamer="Kai Cenat", status="pending_review", hook="h", caption="c", hashtags=[],
                          preview=str(app.cfg.data_dir / "previews" / "p.mp4"))
    code, _, body = http(base + "/api/clips?status=pending_review")
    assert code == 200 and json.loads(body)[0]["preview_url"] == "/media/previews/p.mp4"
    http(base + f"/api/clips/{cid}/edit", {"caption": "new caption", "hashtags": "gta6 kai"})
    code, _, body = http(base + f"/api/clips/{cid}/approve", {})
    c = json.loads(body)
    assert code == 200 and c["status"] == "approved" and c["caption"] == "new caption"
    code, _, body = http(base + f"/api/clips/{cid}/approve", {})
    assert code == 400


def test_dashboard_settings_round_trip_and_validation(gui):
    app, base = gui
    code, _, body = http(base + "/api/settings", {"posting.mode": "auto", "analysis.pre_roll_s": 42})
    assert code == 200 and json.loads(body)["posting.mode"] == "auto" and app.cfg["analysis"]["pre_roll_s"] == 42
    code, _, body = http(base + "/api/settings", {"posting.mode": "nope"})
    assert code == 400 and b"must be one of" in body


def test_video_streams_with_byte_ranges(gui):
    app, base = gui
    f = app.cfg.data_dir / "previews" / "v.mp4"
    f.write_bytes(bytes(range(256)) * 40)
    code, h, body = http(base + "/media/previews/v.mp4", headers={"Range": "bytes=100-199"})
    assert code == 206 and h["Content-Range"] == f"bytes 100-199/{256 * 40}" and body == (bytes(range(256)) * 40)[100:200]
    code, _, _ = http(base + "/media/previews/../clipper.db")
    assert code == 404


def test_poll_now_and_jobs_endpoints(gui):
    app, base = gui
    code, _, _ = http(base + "/api/poll", {})
    assert code == 200 and app._poll_now.is_set()
    code, _, body = http(base + "/api/jobs", {"kind": "health"})
    assert code == 200 and json.loads(body)["kind"] == "health"
    code, _, _ = http(base + "/api/jobs", {"kind": "analyze"})
    assert code == 400


# ── money over HTTP ──
def test_money_campaigns_and_submitted_links(gui):
    app, base = gui
    code, _, body = http(base + "/api/money")
    m = json.loads(body)
    assert code == 200 and {r["platform"] for r in m["platforms"]} == {"tiktok", "instagram", "youtube", "x"}
    assert any(c["id"] == "kai-pool" and not c["active"] for c in m["campaigns"])
    code, _, body = http(base + "/api/campaigns", {"name": "Kai pool", "streamers": ["Kai Cenat"],
                                                   "platforms": ["tiktok"], "active": True, "rate_per_1000": 1})
    assert code == 200 and json.loads(body)["id"] == "kai-pool"
    code, _, body = http(base + "/api/campaigns", {"name": "Bad", "streamers": ["Kai Cenat"], "platforms": ["vine"]})
    assert code == 400 and b"platforms" in body
    cid = app.db.add_clip(streamer="Kai Cenat", status="pending_review", hook="h", caption="c", hashtags=[])
    code, _, body = http(base + "/api/clips?status=pending_review")
    assert json.loads(body)[0]["campaign_hint"] == "Kai pool"
    app.db.log_post(cid, "spc_tt", "tiktok", "https://t/1", True, campaign="kai-pool")
    pid = app.db.all("SELECT id FROM posts")[0]["id"]
    m = json.loads(http(base + "/api/money")[2])
    assert [p["id"] for p in m["submit"]] == [pid]
    code, _, body = http(base + f"/api/posts/{pid}/submitted", {"submitted": True})
    assert code == 200 and json.loads(body)["submitted_at"]
    assert json.loads(http(base + "/api/money")[2])["submit"] == []
    code, _, _ = http(base + "/api/campaigns/kai-pool/delete", {})
    assert code == 200 and app.campaigns.get("kai-pool") is None
    code, _, body = http(base + "/api/money/followers", {"tiktok": "1,234"})
    assert code == 200 and json.loads(body)["tiktok"]["followers"] == 1234


def test_video_upload_goes_to_the_inbox_safely(gui):
    app, base = gui

    def upload(name, data, extra=None):
        req = urllib.request.Request(base + "/api/upload?name=" + urllib.request.quote(name), data=data,
                                     headers={"X-Clipper": "1", "Content-Type": "application/octet-stream",
                                              **(extra or {})}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    code, j = upload("../../My Clip (1).MOV", b"\0" * 5000)
    assert code == 200 and j["name"] == "My_Clip_1.mov"
    assert (app.cfg.data_dir / "inbox" / "My_Clip_1.mov").stat().st_size == 5000
    code, j = upload("My Clip (1).MOV", b"\0" * 10)
    assert code == 200 and j["name"] != "My_Clip_1.mov"                  # never overwrites
    code, j = upload("notes.txt", b"hello")
    assert code == 400
    code, j = upload("x.mp4", b"\0" * 10, {"X-Clipper": ""})
    assert code == 403
    names = [f["name"] for f in json.loads(http(base + "/api/inbox")[2])]
    assert "My_Clip_1.mov" in names
    code, _, body = http(base + "/api/jobs", {"kind": "original", "file": "My_Clip_1.mov"})
    assert code == 400 and b"headline" in body
    code, _, body = http(base + "/api/jobs", {"kind": "original", "file": "missing.mp4", "headline": "H"})
    assert code == 400 and b"not found" in body
