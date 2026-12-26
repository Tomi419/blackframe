"""Results: programme thresholds, reading views from each platform, warnings."""
import datetime as dt
import sqlite3
import time

import pytest

from clipper.db import DB
from clipper.money import (MoneyTracker, best_hours, item_metrics, item_time, post_key, programmes, progress,
                           top_posts, youtube_views_needed)
from clipper.poster import Poster



@pytest.fixture
def db(cfg):
    return DB(cfg.data_dir / "clipper.db")


def wait_for(cond, secs=5):
    end = time.time() + secs
    while not cond() and time.time() < end:
        time.sleep(0.02)
    return cond()


def test_youtube_bar_doubles_on_1_february_2027():
    assert youtube_views_needed(dt.date(2027, 1, 31)) == 10_000_000
    assert youtube_views_needed(dt.date(2027, 2, 1)) == 20_000_000


def test_progress_needs_both_followers_and_views():
    assert not progress("tiktok", 12_000, 90_000)["eligible"]
    assert not progress("tiktok", None, 500_000)["eligible"]          # unknown followers never counts as yes
    row = progress("tiktok", 10_000, 100_000)
    assert row["eligible"] and row["followers_pct"] == 100 and row["views_pct"] == 100
    assert progress("instagram", 50_000, 9_000_000)["eligible"] is False   # no UK programme to qualify for
    assert programmes()["x"]["followers"] == 500


def test_metrics_read_whatever_each_platform_calls_them():
    assert item_metrics({"metrics": {"view_count": 1200, "like_count": 30}})["views"] == 1200
    assert item_metrics({"metrics": {"play_count": "77"}})["views"] == 77
    assert item_metrics({"metrics": [{"name": "impressions", "value": 5}]})["views"] == 5
    assert item_metrics({"metrics": {"views": {"value": 9}}})["views"] == 9
    assert item_metrics({"caption": "no metrics"})["views"] is None


def test_feed_times_and_post_ids():
    assert item_time({"posted_at": "2026-11-17T10:00:00Z"}) == dt.datetime(2026, 11, 17, 10,
                                                                          tzinfo=dt.timezone.utc).timestamp()
    assert item_time({"create_time": 1_794_870_953_060}) == pytest.approx(1_794_870_953.06)
    assert post_key("https://www.instagram.com/reel/Df2Qd37AHh5/") == "Df2Qd37AHh5"
    assert post_key("https://www.youtube.com/watch?v=nHtnFuE68MU") == "nHtnFuE68MU"
    assert post_key("https://twitter.com/user/status/2122714103777046950") == "2122714103777046950"
    assert post_key("https://www.tiktok.com/@example.account") == ""


@pytest.fixture
def poster(cfg, db, notifier, pfm):
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = pfm, 0.01
    p.load_accounts()
    return p


def add(db, tmp_path, **kw):
    f = tmp_path / f"c{time.time_ns()}.mp4"
    f.write_bytes(b"\0" * 2048)
    base = dict(streamer="Blackframe", kind="post", file=str(f), preview=str(f), score=70, hook="HOOK", caption="A caption",
                hashtags=["#tag"], yt_title="Title", status="approved", duration=40)
    base.update(kw)
    return db.add_clip(**base)


def test_tracker_sums_window_views_matches_posts_and_alerts_once(cfg, db, notifier, poster, pfm, tmp_path):
    now = time.time()
    cid = add(db, tmp_path, status="posted")
    db.log_post(cid, "spc_ig", "instagram", "https://www.instagram.com/reel/ABC123/", True)
    pfm.feeds["spc_tt"] = [{"posted_at": now - 86400, "metrics": {"view_count": 60_000}},
                           {"posted_at": now - 5 * 86400, "metrics": {"play_count": 50_000}},
                           {"posted_at": now - 40 * 86400, "metrics": {"view_count": 900_000}}]   # outside 30 days
    pfm.feeds["spc_ig"] = [{"platform_url": "https://instagram.com/reel/ABC123", "posted_at": now - 3600,
                            "metrics": {"views": 321}}]
    pfm.feeds["spc_x"] = RuntimeError("Post for Me 403: missing feeds permission")
    t = MoneyTracker(cfg, db, notifier, lambda: poster)
    t.refresh()
    rows = {r["platform"]: r for r in t.platform_rows()}
    assert rows["tiktok"]["views_now"] == 110_000 and rows["tiktok"]["followers_now"] is None
    assert "reconnect" in rows["x"]["error"]
    assert db.all("SELECT views FROM posts WHERE clip_id=?", (cid,))[0]["views"] == 321
    assert "eligible" not in notifier.names()
    t.set_followers({"tiktok": "10,500"})                              # typed in from the app
    assert notifier.names().count("eligible") == 1
    t.refresh()
    assert notifier.names().count("eligible") == 1                     # only once
    with pytest.raises(ValueError):
        t.set_followers({"myspace": 3})


def test_old_databases_gain_the_new_columns(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE posts(id INTEGER PRIMARY KEY, clip_id INTEGER, account_id TEXT, platform TEXT,"
                      " posted_at REAL, url TEXT, ok INTEGER, error TEXT);")
    con.execute("INSERT INTO posts(clip_id, url, ok) VALUES (1, 'https://x', 1)")
    con.commit()
    con.close()
    db = DB(path)
    row = db.all("SELECT * FROM posts")[0]
    assert {"views", "pfm_post_id"} <= set(row) and row["url"] == "https://x"
    assert {"kind", "media", "platforms", "scheduled_at", "options"} <= {r["name"] for r in db.all("PRAGMA table_info(clips)")}


def test_tiktok_views_match_by_time_when_only_the_profile_link_was_saved(cfg, db, notifier, poster, tmp_path):
    from clipper.money import MoneyTracker
    import time as _t
    cid = add(db, tmp_path)
    db.log_post(cid, "spc_tt", "tiktok", "https://www.tiktok.com/@bf", True)
    t0 = db.all("SELECT posted_at FROM posts WHERE clip_id=?", (cid,))[0]["posted_at"]
    t = MoneyTracker(cfg, db, notifier, lambda: poster)
    t._store_post_views("spc_tt", {"url": "https://www.tiktok.com/@bf/video/9", "posted_at": t0 + 60},
                        {"views": 777})
    row = db.all("SELECT views, url FROM posts WHERE clip_id=?", (cid,))[0]
    assert row["views"] == 777 and row["url"].endswith("/video/9")


def test_reach_warning_when_recent_posts_collapse(cfg, db, notifier, poster, tmp_path):
    from clipper.money import MoneyTracker
    import time as _t
    now = _t.time()
    for i, v in enumerate([900, 1200, 1100, 800, 1000, 5, 0, 3, 2]):
        cid = add(db, tmp_path)
        db.log_post(cid, "spc_yt", "youtube", f"https://yt/{i}", True)
        db.q("UPDATE posts SET views=?, posted_at=? WHERE clip_id=?", (v, now - (20 - i) * 3 * 3600, cid))
    t = MoneyTracker(cfg, db, notifier, lambda: poster)
    t.reach_check()
    t.reach_check()                                                  # warns once, not every refresh
    warns = [a for n, a in notifier.calls if n == "error" and "youtube" in str(a)]
    assert len(warns) == 1 and "usual ~1000" in warns[0][0]


def test_no_reach_warning_for_normal_ups_and_downs(cfg, db, notifier, poster, tmp_path):
    from clipper.money import MoneyTracker
    import time as _t
    now = _t.time()
    for i, v in enumerate([900, 1200, 1100, 800, 1000, 150, 2000, 60, 90]):
        cid = add(db, tmp_path)
        db.log_post(cid, "spc_yt", "youtube", f"https://yt/{i}", True)
        db.q("UPDATE posts SET views=?, posted_at=? WHERE clip_id=?", (v, now - (20 - i) * 3 * 3600, cid))
    MoneyTracker(cfg, db, notifier, lambda: poster).reach_check()
    assert not [a for n, a in notifier.calls if n == "error"]


def test_top_posts_and_best_hours_only_count_the_hubs_own_posts(db, tmp_path):
    now = time.time()
    old = add(db, tmp_path, status="posted", kind="clip", posted_at=now - 90000)
    db.log_post(old, "spc_tt", "tiktok", "https://t/0", True)
    ids = [add(db, tmp_path, status="posted", yt_title=f"Post {i}", posted_at=now - 90000) for i in range(6)]
    for cid in ids:
        db.log_post(cid, "spc_tt", "tiktok", "https://t/1", True)
        db.log_post(cid, "spc_x", "x", "https://x/1", True)
    assert best_hours(db) == []                                       # not enough numbers yet
    db.q("UPDATE posts SET views=clip_id*100, posted_at=?", (now - 90000,))
    assert [t["id"] for t in top_posts(db)] == ids[::-1] and top_posts(db)[0]["views"] == ids[-1] * 200
    hours = best_hours(db)
    assert len(hours) == 1 and hours[0]["posts"] == 12
