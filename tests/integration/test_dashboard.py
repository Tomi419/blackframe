"""The dashboard over real HTTP: making posts, the plan, the library, settings, and what it refuses."""
import json
import threading
import time
import urllib.error
import urllib.request

import pytest
from conftest import make_video
from PIL import Image

from clipper.app import App
from clipper.gui import start_gui
from clipper.poster import Poster


@pytest.fixture
def gui(cfg, notifier, pfm):
    app = App(cfg, notifier=notifier)
    app.poster = Poster(cfg, app.db, notifier)
    app.poster.api = pfm
    app.poster.load_accounts()
    app.poster._save_limits(last_slot=time.time())
    srv = start_gui(app, port=0)
    Image.new("RGB", (40, 40), "blue").save(cfg.library / "pic.jpg")
    yield app, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def http(url, body=None, headers=None, raw=False):
    data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
    h = {"X-Clipper": "1"} if data is not None and headers is None else headers or {}
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                urllib.request.Request(url, data=data, headers=h), timeout=30) as r:
            b = r.read()
            return r.status, b if raw else json.loads(b)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


@pytest.fixture
def video(gui, sample_video):
    (gui[0].cfg.library / "talk.mp4").write_bytes(sample_video.read_bytes())
    return "library/talk.mp4"


def test_page_and_state(gui):
    app, base = gui
    s, page = http(base + "/", raw=True)
    assert s == 200 and b"Blackframe" in page
    assert b'data-tab="live"' not in page and b"streamer" not in page.lower() and b"gta" not in page.lower()
    s, st = http(base + "/api/state")
    assert s == 200 and {a["platform"] for a in st["accounts"]} == {"tiktok", "instagram", "youtube", "x"}


def test_other_sites_and_hosts_are_blocked(gui):
    _, base = gui
    assert http(base + "/api/posts", {"caption": "x"}, headers={"Content-Type": "application/json"})[0] == 403
    assert http(base + "/api/state", headers={"Host": "evil.example"})[0] == 403
    for bad in ("/media/library/..%2Fclipper.db", "/media/library/../clipper.db", "/media/work/x.mp4",
                "/media/library/.hidden.mp4", "/media/library/settings.json"):
        assert http(base + bad)[0] == 404


def test_state_never_shows_a_key(gui, monkeypatch):
    monkeypatch.setenv("POST_FOR_ME_API_KEY", "pfm_secret_value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-value")
    assert "secret" not in json.dumps(http(gui[1] + "/api/state")[1])


def test_draft_edit_queue_and_post_now(gui, pfm):
    app, base = gui
    s, r = http(base + "/api/posts", {"media": ["library/pic.jpg"], "caption": "Hello #hi", "hashtags": "one two",
                                      "platforms": ["tiktok", "x"], "ai": True, "when": "draft"})
    cid = r["id"]
    d = http(base + "/api/posts?status=pending_review")[1][0]
    assert s == 200 and d["media"][0]["ref"] == "library/pic.jpg" and d["options"]["ai"] is True
    assert d["platforms"] == ["tiktok", "x"] and d["hashtags"] == ["#one", "#two"]
    s, r = http(base + "/api/posts", {"id": cid, "media": ["library/pic.jpg"], "caption": "Better",
                                      "platforms": ["tiktok", "x"], "ai": True, "when": "queue"})
    assert r["id"] == cid and app.db.clip(cid)["status"] == "approved"
    plan = http(base + "/api/plan")[1]
    assert plan["items"][0]["id"] == cid and plan["items"][0]["at"] == plan["slots"][0]
    assert http(base + f"/api/posts/{cid}/now", {})[0] == 200
    app.poster.tick()
    assert pfm.posts[0]["caption"] == "Better" and sorted(pfm.posts[0]["ids"]) == ["spc_tt", "spc_x"]
    assert pfm.posts[0]["confs"][0]["configuration"]["is_ai_generated"] is True
    s, r = http(base + "/api/posts", {"id": cid, "caption": "too late", "platforms": ["x"], "when": "draft"})
    assert s == 400 and "already gone out" in r["error"]
    assert http(base + f"/api/posts/{cid}/delete", {})[0] == 400


def test_schedule_at_a_time(gui):
    app, base = gui
    at = time.time() + 86400
    cid = http(base + "/api/posts", {"caption": "Words", "platforms": ["x"], "when": at})[1]["id"]
    assert abs(app.db.clip(cid)["scheduled_at"] - at) < 1
    s, r = http(base + "/api/posts", {"caption": "Words", "platforms": ["x"], "when": time.time() - 7200})
    assert s == 400 and "passed" in r["error"]
    http(base + f"/api/posts/{cid}/draft", {})
    assert app.db.clip(cid)["scheduled_at"] is None


def test_check_and_refusals_are_readable(gui, video):
    _, base = gui
    c = http(base + "/api/posts/check", {"media": [video], "caption": "A title\nmore", "hashtags": "tag", "paid": True})[1]
    assert c["title"] == "A title" and all(p["problem"] == "" for p in c["platforms"].values())
    assert c["platforms"]["x"]["text"].startswith("#ad A title")
    for body, why in [({"caption": "", "when": "queue"}, "add a photo"),
                      ({"caption": "x", "platforms": [], "when": "queue"}, "at least one platform"),
                      ({"caption": "x", "platforms": ["tiktok"], "when": "queue"}, "TikTok needs"),
                      ({"caption": "x", "media": ["library/gone.mp4"]}, "no longer in the library"),
                      ({"caption": "x", "media": ["../../.env"]}, "unknown file")]:
        s, r = http(base + "/api/posts", body)
        assert s == 400 and why in r["error"], r


def test_format_makes_a_new_vertical_copy(gui, tmp_path):
    app, base = gui
    make_video(app.cfg.library / "short.mp4", 6, burst=(2, 3))
    video = "library/short.mp4"
    r = http(base + "/api/posts", {"media": [video], "caption": "c", "platforms": ["tiktok"], "when": "draft",
                                   "format": {"on": True, "headline": "Hi", "layout": "fill"}})[1]
    end = time.time() + 90
    while (j := next(j for j in http(base + "/api/jobs")[1] if j["id"] == r["job"]))["status"] == "running" \
            and time.time() < end:
        time.sleep(0.3)
    assert j["status"] == "done", j
    p = http(base + "/api/posts?status=pending_review")[1][0]
    assert p["media"][0]["ref"].startswith("clips/post_") and p["hook"] == "Hi"
    # opening it again and saving keeps the rendered copy
    assert http(base + "/api/posts", {"id": p["id"], "media": [p["media"][0]["ref"]], "caption": "d",
                                      "platforms": ["tiktok"], "when": "draft"})[0] == 200


def test_library_upload_stream_and_delete(gui, sample_video):
    app, base = gui
    data = sample_video.read_bytes()
    s, r = http(base + "/api/upload?name=..%2F..%2Fmy%20clip!.MP4", data)
    assert s == 200 and r["ref"] == "library/my_clip.mp4" and (app.cfg.library / "my_clip.mp4").read_bytes() == data
    assert http(base + "/api/upload?name=evil.sh", b"x")[0] == 400
    s, r = http(base + "/api/upload?name=broken.mp4", b"not a video")
    assert s == 400 and not (app.cfg.library / "broken.mp4").exists()
    req = urllib.request.Request(base + "/media/library/my_clip.mp4", headers={"Range": "bytes=10-19"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as res:
        assert res.status == 206 and res.read() == data[10:20]
    cid = http(base + "/api/posts", {"media": ["library/my_clip.mp4"], "platforms": ["tiktok"], "when": "draft"})[1]["id"]
    s, r = http(base + "/api/library/delete", {"ref": "library/my_clip.mp4"})
    assert s == 400 and "hasn't gone out" in r["error"]
    http(base + f"/api/posts/{cid}/delete", {})
    assert http(base + "/api/library/delete", {"ref": "library/my_clip.mp4"})[0] == 200
    assert "my_clip.mp4" not in json.dumps(http(base + "/api/library")[1])


def test_posts_from_before_the_hub_stay_out_of_the_way(gui):
    app, base = gui
    old = app.db.add_clip(streamer="Someone", platform="twitch", status="posted", hook="OLD", posted_at=time.time())
    app.db.add_clip(streamer="Someone", platform="twitch", status="failed", hook="OLD FAIL")
    assert http(base + "/api/posts?status=posted,failed")[1] == []
    assert [p["id"] for p in http(base + "/api/posts?status=posted&old=1")[1]] == [old]
    assert http(base + "/api/state")[1]["counts"] == {}


def test_a_test_post_can_never_join_the_queue(gui):
    app, base = gui
    cid = app.db.add_clip(streamer="TEST", platform="test", kind="test", status="test_pending", hook="T")
    assert http(base + f"/api/posts/{cid}/now", {})[0] == 400
    assert http(base + f"/api/posts/{cid}/approve", {})[0] == 200
    assert app.db.clip(cid)["status"] == "test_approved"


def test_settings_keys_results_and_unknown_routes(gui, monkeypatch, pfm):
    app, base = gui
    assert http(base + "/api/settings", {"posting.slots": "7:00"})[1]["posting.slots"] == ["07:00"]
    assert http(base + "/api/settings", {"posting.slots": "late"})[0] == 400
    saved = []
    monkeypatch.setattr(app.cfg, "set_key", lambda n, v: saved.append(n))
    monkeypatch.setattr("clipper.poster.PostForMe", lambda key: pfm)
    assert http(base + "/api/keys", {"name": "POST_FOR_ME_API_KEY", "value": "pfm_live_1"})[0] == 200
    assert saved == ["POST_FOR_ME_API_KEY"]
    r = http(base + "/api/results")[1]
    assert len(r["platforms"]) == 4 and r["top"] == []
    assert http(base + "/api/results/followers", {"tiktok": "120"})[0] == 200
    assert http(base + "/api/jobs", {"kind": "nope"})[0] == 400 and http(base + "/api/nope")[0] == 404
    assert http(base + "/api/posts/999/now", {})[0] == 404


def test_stills_and_bringing_back_a_deleted_draft(gui, video):
    _, base = gui
    for ref in ("library/pic.jpg", video):
        s, img = http(base + "/thumb/" + ref, raw=True)
        assert s == 200 and img[:2] == b"\xff\xd8"
    for bad in ("library/..%2Fclipper.db", "work/x.mp4", "library/gone.mp4"):
        assert http(base + "/thumb/" + bad)[0] == 404
    cid = http(base + "/api/posts", {"media": ["library/pic.jpg"], "caption": "Oops", "when": "draft"})[1]["id"]
    assert http(base + f"/api/posts/{cid}/delete", {})[0] == 200
    assert cid not in [p["id"] for p in http(base + "/api/posts?status=pending_review")[1]]
    assert http(base + f"/api/posts/{cid}/draft", {})[0] == 200
    assert cid in [p["id"] for p in http(base + "/api/posts?status=pending_review")[1]]
