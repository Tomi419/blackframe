"""When posts go out: exact times, the queue's slots, limits, and catching up."""
import json
import time

import pytest
import requests

from clipper.db import DB
from clipper.poster import Poster, slot_times


@pytest.fixture
def db(cfg):
    return DB(cfg.data_dir / "clipper.db")


@pytest.fixture
def poster(cfg, db, notifier, pfm):
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = pfm, 0.01
    p.load_accounts()
    p._accounts_at = time.time()
    p._save_limits(last_slot=time.time() - 60)                # no slot is due unless a test says so
    return p


@pytest.fixture
def add(db, tmp_path):
    def make(**kw):
        f = tmp_path / f"v{time.time_ns()}.mp4"
        f.write_bytes(b"\0" * 100)
        base = dict(streamer="Blackframe", kind="post", status="approved", caption=f"cap {time.time_ns()}", hashtags=[],
                    file=str(f), media=[{"file": str(f), "kind": "video", "duration": 20}], duration=20)
        return db.add_clip(**{**base, **kw})
    return make


def slot_due(poster, cfg):
    """Make one queue slot fall 5 minutes ago."""
    cfg.raw["posting"]["slots"] = [time.strftime("%H:%M", time.localtime(time.time() - 300))]
    poster._save_limits(last_slot=time.time() - 3600)


def test_slots_are_in_local_time_and_after_the_start():
    now = time.time()
    s = slot_times(["09:00", "18:30"], now, days=3)
    assert s == sorted(s) and s[0] > now and {time.strftime("%H:%M", time.localtime(t)) for t in s} == {"09:00", "18:30"}


def test_a_scheduled_post_waits_for_its_time_then_goes_everywhere_it_should(poster, db, pfm, add):
    cid = add(scheduled_at=time.time() + 600, platforms=["tiktok", "x"])
    poster.tick()
    assert pfm.posts == []
    db.set_clip(cid, scheduled_at=time.time() - 5)
    poster.tick()
    assert len(pfm.posts) == 1 and sorted(pfm.posts[0]["ids"]) == ["spc_tt", "spc_x"]
    poster.tick()
    assert len(pfm.posts) == 1 and db.clip(cid)["status"] == "posted"            # once


def test_a_post_missed_by_hours_goes_back_to_drafts(poster, db, pfm, add, notifier):
    cid = add(scheduled_at=time.time() - 13 * 3600)
    poster.tick()
    c = db.clip(cid)
    assert pfm.posts == [] and c["status"] == "pending_review" and "Missed its time" in c["reason"]
    assert "error" in notifier.names()


def test_the_queue_sends_one_post_per_slot_oldest_first(poster, db, cfg, pfm, add):
    a, b = add(), add()
    poster.tick()
    assert pfm.posts == []                                                       # no slot yet
    slot_due(poster, cfg)
    poster.tick()
    poster.tick()
    assert db.clip(a)["status"] == "posted" and db.clip(b)["status"] == "approved" and len(pfm.posts) == 1


def test_an_empty_queue_lets_the_slot_pass(poster, cfg, pfm, add):
    slot_due(poster, cfg)
    poster.tick()
    add()
    poster.tick()
    assert pfm.posts == []


def test_the_first_start_never_uses_a_slot_from_before_it(cfg, db, notifier, pfm, add):
    p = Poster(cfg, db, notifier)
    p.api = pfm
    p.load_accounts()
    p._accounts_at = time.time()
    add()
    cfg.raw["posting"]["slots"] = [time.strftime("%H:%M", time.localtime(time.time() - 300))]
    p.tick()
    p.tick()
    assert pfm.posts == []


def test_missing_media_goes_back_to_drafts_instead_of_blocking(poster, db, cfg, pfm, add):
    gone = add(file="/nope.mp4", media=[{"file": "/nope.mp4", "kind": "video", "duration": 9}])
    ok = add()
    slot_due(poster, cfg)
    poster.tick()
    assert db.clip(gone)["status"] == "pending_review" and db.clip(ok)["status"] == "posted"


def test_photos_go_out_in_order_and_png_becomes_jpg(poster, db, pfm, add, tmp_path):
    from PIL import Image
    files = [tmp_path / "one.png", tmp_path / "two.jpg"]
    for f in files:
        Image.new("RGB", (20, 20), "red").save(f)
    add(scheduled_at=time.time() - 1, media=[{"file": str(f), "kind": "image", "duration": 0} for f in files])
    poster.tick()
    assert [u.suffix for u in pfm.uploads] == [".jpg", ".jpg"] and pfm.uploads[0].name.startswith("one")
    assert len(pfm.posts[0]["media"]) == 2 and "spc_yt" not in pfm.posts[0]["ids"]      # YouTube has no photos


def test_words_alone_go_to_x_only(poster, pfm, add):
    add(scheduled_at=time.time() - 1, media=[], file="", caption="Just a thought")
    poster.tick()
    assert pfm.posts[0]["ids"] == ["spc_x"] and pfm.posts[0]["media"] == []


def test_a_full_platform_is_left_out_and_catches_up_later(poster, db, cfg, pfm, add):
    cfg.raw["posting"]["youtube_max_uploads_per_day"] = 1
    db.log_post(0, "spc_yt", "youtube", "https://y/0", True)
    cid = add(scheduled_at=time.time() - 1)
    poster.tick()
    assert sorted(pfm.posts[0]["ids"]) == ["spc_ig", "spc_tt", "spc_x"]
    poster.tick()
    assert len(pfm.posts) == 1
    db.q("UPDATE posts SET posted_at=? WHERE platform='youtube'", (time.time() - 90000,))
    poster.tick()
    assert pfm.posts[1]["ids"] == ["spc_yt"] and [c["id"] for c in poster.backlog("youtube")] == []
    assert db.clip(cid)["status"] == "posted"


def test_a_limit_error_pauses_that_platform_only(poster, db, add, pfm):
    cid = add(status="posted", posted_at=time.time() - 60)
    db.log_post(cid, "spc_tt", "tiktok", "", True, "pending", pfm_post_id="sp_t")
    pfm.results = lambda pid: [{"social_account_id": "spc_tt", "success": False, "error": "spam_risk_too_many_posts"}]
    poster._collect(db.clip(cid), "sp_t", [("tiktok", poster.accounts["tiktok"][0])])
    assert poster.paused_until("tiktok") > time.time() and poster.paused_until("x") == 0


def test_the_same_moment_is_never_posted_twice(poster, db, cfg, pfm, add):
    slot_due(poster, cfg)
    first = add(kind="cut", session_id=7, wall_start=100, duration=40, status="posted")
    again = add(kind="cut", session_id=7, wall_start=110, duration=40)
    poster.tick()
    assert db.clip(again)["status"] == "rejected" and str(first) in db.clip(again)["results"] and pfm.posts == []


def test_a_post_pulled_back_at_the_last_second_does_not_go_out(poster, db, pfm, add):
    cid = add(scheduled_at=time.time() - 1)
    stale = db.clip(cid)
    db.set_clip(cid, status="pending_review", scheduled_at=None)                 # you moved it to Drafts
    poster.publish(stale, poster.available(stale))
    assert pfm.posts == [] and db.clip(cid)["status"] == "pending_review"


def test_a_rejected_key_is_explained_once_and_nothing_is_lost(poster, db, pfm, add, notifier):
    def no(platform=None):
        r = requests.Response()
        r.status_code = 401
        raise requests.HTTPError("401", response=r)
    works, pfm.accounts = pfm.accounts, no
    cid = add(scheduled_at=time.time() - 1)
    poster.ensure_accounts(force=True)
    poster.ensure_accounts(force=True)
    poster.tick()
    assert "Paste a new key" in poster.account_error and notifier.names().count("error") == 1
    assert pfm.posts == [] and db.clip(cid)["status"] == "approved"
    pfm.accounts = works
    poster.ensure_accounts(force=True)
    poster.tick()
    assert poster.account_error == "" and len(pfm.posts) == 1


def test_a_catch_up_that_keeps_failing_stops(poster, db, pfm, add):
    cid = add(status="posted", posted_at=time.time() - 60, platforms=["tiktok"])

    def refuse(*a, **k):
        raise RuntimeError("Post for Me 400: bad media")
    pfm.create_post = refuse
    for _ in range(6):
        poster.tick()
        db.q("UPDATE posts SET posted_at=?", (time.time() - 7200,))
    assert db.all("SELECT COUNT(*) n FROM posts WHERE clip_id=?", (cid,))[0]["n"] == 3
    assert json.loads((poster.cfg.data_dir / "platform_limits.json").read_text())["since"]
