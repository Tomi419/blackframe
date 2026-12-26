"""Daily cleanup only removes the app's own leftovers, and health sampling never crashes."""
import os
import time

from clipper.db import DB
from clipper.maintenance import cleanup, sample_health

DAY = 86400


def touch(p, age_s, size=200_000):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\0" * size)
    t = time.time() - age_s
    os.utime(p, (t, t))
    return p


def test_cleanup_removes_only_the_apps_own_leftovers(cfg, tmp_path):
    d, now = cfg.data_dir, time.time()
    db = DB(d / "clipper.db")
    old_scratch = touch(d / "work" / "c_caps" / "s0001.png", 3 * DAY)
    new_scratch = touch(d / "work" / "d_caps" / "s0001.png", 3600)
    files = {}
    for name, status, age in [("binned", "rejected", 9), ("binned_new", "rejected", 1), ("posted", "posted", 15),
                              ("pending", "pending_review", 30)]:
        files[name] = touch(d / "clips" / f"{name}.mp4", age * DAY)
        db.add_clip(streamer="B", kind="cut", status=status, file=str(files[name]), created_at=now - age * DAY)
    mine = touch(d / "inbox" / "holiday.mp4", 99 * DAY)                    # a library original in a binned post
    outside = touch(tmp_path / "outside.mp4", 99 * DAY)
    for f in (mine, outside):
        db.add_clip(streamer="B", kind="post", status="rejected", file=str(f),
                    media=[{"file": str(f), "kind": "video", "duration": 9}], created_at=now - 99 * DAY)
    shared = touch(d / "clips" / "shared.mp4", 20 * DAY)                    # binned once, but used by a draft too
    for status in ("rejected", "pending_review"):
        db.add_clip(streamer="B", kind="cut", status=status, file=str(shared), created_at=now - 20 * DAY)

    res = cleanup(d, db, {})
    assert not old_scratch.exists() and new_scratch.exists()
    assert not files["binned"].exists() and files["binned_new"].exists()
    assert files["posted"].exists() and files["pending"].exists() and shared.exists()
    assert mine.exists() and outside.exists()
    assert res["freed_mb"] > 0


def test_health_sample_has_the_basics(cfg):
    h = sample_health(cfg.data_dir)
    assert h["disk_free_gb"] > 0 and 0 < h["disk_used_pct"] < 100 and h["cpus"] >= 1


def test_posted_videos_are_deleted_once_every_platform_has_its_link(cfg):
    from clipper.maintenance import delete_posted_videos
    d = cfg.data_dir
    db = DB(d / "clipper.db")
    now = time.time()

    def posted(name, plats, pending=(), age_h=1, duration=50):
        f, p = touch(d / "clips" / f"{name}.mp4", 60), touch(d / "previews" / f"{name}_p.mp4", 60)
        cid = db.add_clip(streamer="K", status="posted", file=str(f), preview=str(p), hook="h", duration=duration,
                          created_at=now - age_h * 3600, posted_at=now - age_h * 3600)
        for pl in plats:
            db.log_post(cid, f"acc-{pl}", pl, f"https://{pl}/v", True, "pending" if pl in pending else "")
        return f, p

    everywhere = posted("all", ["tiktok", "instagram", "youtube", "x"])
    yt_waiting = posted("yt_backlog", ["tiktok", "instagram", "x"])            # YouTube still to catch up
    still_publishing = posted("pending", ["tiktok", "instagram", "youtube", "x"], pending=["youtube"])
    long_clip = posted("long", ["tiktok", "instagram", "youtube"], duration=160)   # too long for X: not needed
    gave_up = posted("old", ["tiktok"], age_h=80)                               # catch-up window over
    review = touch(d / "clips" / "review.mp4", 60)
    db.add_clip(streamer="K", status="pending_review", file=str(review), hook="h", created_at=now)

    res = delete_posted_videos(d, db, cfg.raw)
    for f in (*everywhere, *long_clip, *gave_up):
        assert not f.exists()
    for f in (*yt_waiting, *still_publishing, review):
        assert f.exists()
    assert res["files"] == 6
    assert delete_posted_videos(d, db, cfg.raw)["files"] == 0                   # nothing twice


def test_posted_library_originals_are_kept(cfg):
    from clipper.maintenance import delete_posted_videos
    d = cfg.data_dir
    db = DB(d / "clipper.db")
    mine = touch(d / "inbox" / "mine.mp4", 60)
    cid = db.add_clip(streamer="B", kind="post", status="posted", file=str(mine), platforms=["tiktok"],
                      media=[{"file": str(mine), "kind": "video", "duration": 9}], posted_at=time.time() - 3600)
    db.log_post(cid, "a", "tiktok", "https://t/1", True)
    delete_posted_videos(d, db, cfg.raw)
    assert mine.exists()
