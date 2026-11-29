"""Daily cleanup only removes the clipper's own leftovers, and health sampling never crashes."""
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


def test_cleanup_rules(cfg, tmp_path):
    d = cfg.data_dir
    db = DB(d / "clipper.db")
    orphan = touch(d / "segments" / "kai_1" / "seg_a.ts", 7 * 3600)
    recording = touch(d / "segments" / "kai_2" / "seg_b.ts", 60)          # being recorded now
    old_scratch = touch(d / "work" / "c_caps" / "s0001.png", 3 * DAY)
    new_scratch = touch(d / "work" / "d_caps" / "s0001.png", 3600)
    files = {}
    for name, status, age in [("binned", "rejected", 4), ("binned_new", "rejected", 1), ("posted_old", "posted", 15),
                              ("posted_new", "posted", 5), ("pending", "pending_review", 30)]:
        f = touch(d / "clips" / f"{name}.mp4", age * DAY)
        files[name] = f
        db.add_clip(streamer="K", status=status, file=str(f), preview="", hook="h", created_at=time.time() - age * DAY)
    outside = touch(tmp_path / "outside.mp4", 99 * DAY)
    db.add_clip(streamer="K", status="rejected", file=str(outside), hook="h", created_at=time.time() - 99 * DAY)

    res = cleanup(d, db, {})
    assert not orphan.exists() and recording.exists()
    assert not old_scratch.exists() and new_scratch.exists()
    assert not files["binned"].exists() and files["binned_new"].exists()
    assert files["posted_old"].exists() and files["posted_new"].exists()   # posted: delete_posted_videos' job
    assert files["pending"].exists()                       # never touches clips awaiting review
    assert outside.exists()                                 # never touches anything outside data/
    assert res["freed_mb"] > 0 and res["removed"]["orphaned recordings"] == 1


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


def test_sessions_left_open_by_a_restart_are_closed(cfg):
    d = cfg.data_dir
    db = DB(d / "clipper.db")
    a = db.start_session("Lacy", "twitch", "1", "gta", "Grand Theft Auto VI")
    b = db.start_session("Lacy", "twitch", "1", "gta", "Grand Theft Auto VI")      # restart: new row, a left open
    db.touch_session(b)
    assert db.close_orphan_sessions() == 2
    rows = {r["id"]: r for r in db.all("SELECT * FROM sessions")}
    assert rows[a]["ended_at"] == rows[b]["started_at"]                          # ends where the next one began
    assert rows[b]["ended_at"] == rows[b]["last_seen"]
    assert db.close_orphan_sessions() == 0


def test_early_own_videos_count_as_originals(cfg):
    db = DB(cfg.data_dir / "clipper.db")
    own = db.add_clip(streamer="Blackframe", platform="manual", status="posted", hook="NEW GTA 6 CONTROVERSY")
    stream = db.add_clip(streamer="Kai Cenat", platform="twitch", status="posted", hook="h")
    assert db.label_own_videos() == 1
    assert db.clip(own)["kind"] == "original" and db.clip(stream)["kind"] == "clip"
