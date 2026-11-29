"""Money: platform thresholds, campaign briefs on posts, the 30-minute submit ping, and view tracking."""
import datetime as dt
import json
import sqlite3
import time

import pytest

from clipper.db import DB
from clipper.money import (CampaignError, CampaignStore, MoneyTracker, campaign_caption, campaign_rows,
                           item_metrics, item_time, post_key, programmes, progress, submit_queue,
                           youtube_views_needed)
from clipper.poster import Poster

NAMES = ["iShowSpeed", "Kai Cenat", "Adin Ross", "StableRonaldo", "Lacy"]


@pytest.fixture
def db(cfg):
    return DB(cfg.data_dir / "clipper.db")


@pytest.fixture
def store(cfg):
    return CampaignStore(cfg.data_dir / "campaigns.json", NAMES)


def kai_campaign(store, **kw):
    c = {"name": "Kai Cenat pool", "streamers": ["Kai Cenat"], "platforms": ["tiktok", "instagram", "youtube"],
         "disclosure": "#ad", "tags": "#kaicenat @kaicenat", "active": True, "rate_per_1000": 1.5,
         "url": "https://contentrewards.com/c/campaigns/abc"}
    c.update(kw)
    return store.upsert(c)


def wait_for(cond, secs=5):
    end = time.time() + secs
    while not cond() and time.time() < end:
        time.sleep(0.02)
    return cond()


# ── platform programmes ──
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


# ── feed parsing ──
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
    assert post_key("https://www.tiktok.com/@blackframe.kingdom") == ""


# ── campaigns ──
def test_seeded_campaigns_start_switched_off(store):
    assert {c["id"] for c in store.all()} >= {"kai-pool", "lacy-30-day", "core-pool"}
    assert not any(c["active"] for c in store.all())
    assert store.for_clip("Kai Cenat") is None                         # nothing is tagged until you switch it on


def test_campaign_validation(store):
    with pytest.raises(CampaignError, match="platforms"):
        kai_campaign(store, platforms=["myspace"])
    with pytest.raises(CampaignError, match="unknown streamer"):
        kai_campaign(store, streamers=["Nobody"])
    with pytest.raises(CampaignError, match="end date"):
        kai_campaign(store, ends="next week")
    with pytest.raises(CampaignError, match="https"):
        kai_campaign(store, url="http://example.com")
    c = kai_campaign(store, rate_per_1000="$1.50", platforms="tiktok, youtube")
    assert c["rate_per_1000"] == 1.5 and c["platforms"] == ["tiktok", "youtube"] and c["id"] == "kai-cenat-pool"


def test_only_live_campaigns_pick_up_clips(store):
    kai_campaign(store, ends="2026-11-30")
    assert store.for_clip("Kai Cenat", dt.date(2026, 11, 30))["name"] == "Kai Cenat pool"
    assert store.for_clip("Kai Cenat", dt.date(2026, 12, 1)) is None    # ended
    assert store.for_clip("Lacy", dt.date(2026, 11, 20)) is None        # not his campaign


def test_campaign_caption_puts_disclosure_first_and_adds_required_text():
    cap = campaign_caption("Kai gets 5 stars 💀\n\n#kaicenat #gta6", {"disclosure": "#ad",
                                                                      "tags": "#kaicenat @kaicenat #KaiPool"})
    head, tail = cap.split("\n\n")
    assert head.startswith("#ad Kai gets 5 stars")
    assert "@kaicenat" in tail and "#KaiPool" in tail and tail.count("#kaicenat") == 1


# ── posting campaign clips ──
@pytest.fixture
def poster(cfg, db, notifier, pfm):
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = pfm, 0.01
    p.load_accounts()
    return p


def add(db, tmp_path, **kw):
    f = tmp_path / f"c{time.time_ns()}.mp4"
    f.write_bytes(b"\0" * 2048)
    base = dict(streamer="Kai Cenat", file=str(f), preview=str(f), score=70, hook="HOOK", caption="Kai crashes",
                hashtags=["#kaicenat"], yt_title="Kai", status="approved", duration=40)
    base.update(kw)
    return db.add_clip(**base)


def test_campaign_clip_posts_first_with_the_brief_and_pings_to_submit(poster, store, db, pfm, notifier, tmp_path):
    kai_campaign(store)
    plain = add(db, tmp_path, streamer="Adin Ross", score=99)
    camp = add(db, tmp_path, score=60)
    poster.tick()
    assert db.clip(camp)["status"] == "posted" and db.clip(plain)["status"] == "approved"   # campaign went first
    assert db.clip(camp)["campaign"] == "kai-cenat-pool"
    # campaign platforms in one post with the brief's caption, X (not in the brief) in a plain post
    by_ids = {tuple(sorted(p["ids"])): p for p in pfm.posts}
    cp = by_ids[("spc_ig", "spc_tt", "spc_yt")]
    assert cp["caption"].startswith("#ad Kai Cenat: Kai crashes") and "@kaicenat" in cp["caption"]
    assert all(c["configuration"]["caption"].startswith("#ad") for c in cp["confs"])
    xp = by_ids[("spc_x",)]
    assert not xp["caption"].startswith("#ad") and "@kaicenat" not in xp["caption"]
    rows = db.all("SELECT platform, campaign FROM posts WHERE clip_id=?", (camp,))
    assert {r["platform"]: r["campaign"] for r in rows} == {"tiktok": "kai-cenat-pool", "instagram": "kai-cenat-pool",
                                                           "youtube": "kai-cenat-pool", "x": None}
    assert wait_for(lambda: notifier.names().count("campaign_submit") == 3)
    assert wait_for(lambda: notifier.names().count("posted_links") == 2)
    pings = [c[1] for c in notifier.calls if c[0] == "campaign_submit"]
    assert {p[2] for p in pings} == {"tiktok", "instagram", "youtube"} and all(p[3].startswith("https://") for p in pings)


def test_campaign_clips_use_the_shorter_gap(poster, store, db, tmp_path, cfg):
    kai_campaign(store)
    first = add(db, tmp_path, streamer="Adin Ross")
    poster.tick()
    assert db.clip(first)["status"] == "posted"
    plain = add(db, tmp_path, streamer="Lacy")
    poster.tick()
    assert db.clip(plain)["status"] == "approved"                     # 35-minute gap still running
    for p in db.all("SELECT id FROM posts"):                           # pretend 15 minutes passed
        db.q("UPDATE posts SET posted_at=? WHERE id=?", (time.time() - 15 * 60, p["id"]))
    camp = add(db, tmp_path)
    poster.tick()
    assert db.clip(camp)["status"] == "posted" and db.clip(plain)["status"] == "approved"


def test_long_videos_skip_x_and_own_videos_are_never_campaign_posts(poster, store, db, pfm, tmp_path):
    kai_campaign(store, platforms=["tiktok", "instagram", "youtube", "x"])
    own = add(db, tmp_path, streamer="Kai Cenat", kind="original", duration=150)
    poster.tick()
    assert db.clip(own)["status"] == "posted" and db.clip(own)["campaign"] is None
    assert len(pfm.posts) == 1 and "spc_x" not in pfm.posts[0]["ids"]
    assert not pfm.posts[0]["caption"].startswith("#ad")


def test_on_screen_disclosure_uses_a_separate_render(poster, store, db, pfm, tmp_path, monkeypatch):
    kai_campaign(store, on_screen="Paid partnership")
    made = []

    def fake_disclosure(src, out, text, seconds, cfg_r, work):
        made.append((text, seconds))
        out.write_bytes(src.read_bytes())
        return out
    monkeypatch.setattr("clipper.render.add_disclosure", fake_disclosure)
    cid = add(db, tmp_path)
    poster.tick()
    assert made == [("Paid partnership", 3.0)]
    names = sorted(u.name for u in pfm.uploads)
    assert any(n.endswith("_kai-cenat-pool.mp4") for n in names) and len(names) == 2
    assert db.clip(cid)["status"] == "posted"


# ── submit window + estimates ──
def test_submit_queue_and_estimates_count_only_submitted_links(store, db, tmp_path):
    kai_campaign(store)
    cid = add(db, tmp_path, status="posted")
    db.log_post(cid, "spc_tt", "tiktok", "https://t/1", True, campaign="kai-cenat-pool", pfm_post_id="sp_1")
    db.log_post(cid, "spc_yt", "youtube", "https://y/1", True, campaign="kai-cenat-pool", pfm_post_id="sp_1")
    db.q("UPDATE posts SET views=40000")
    q = submit_queue(store, db)
    assert len(q) == 2 and all(not p["late"] and p["deadline"] - p["posted_at"] == 1800 for p in q)
    db.q("UPDATE posts SET submitted_at=? WHERE platform='tiktok'", (time.time(),))
    assert [p["platform"] for p in submit_queue(store, db)] == ["youtube"]
    assert submit_queue(store, db, now=time.time() + 3600)[0]["late"]
    row = next(r for r in campaign_rows(store, db) if r["id"] == "kai-cenat-pool")
    assert row["submitted"] == 1 and row["submitted_views"] == 40000 and row["estimate"] == 60.0


# ── tracking views + the one-time eligibility ping ──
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
    assert {"campaign", "submitted_at", "views", "pfm_post_id"} <= set(row) and row["url"] == "https://x"
    assert {"kind", "campaign"} <= {r["name"] for r in db.all("PRAGMA table_info(clips)")}


# ── campaigns widen what gets recorded, and Claude sees the brief ──
def test_live_campaign_records_its_streamer_outside_gta_but_never_gambling(cfg, notifier):
    from clipper.app import App
    from clipper.platforms.base import LiveInfo

    class Off:
        def check(self, *a): return None
        def check_many(self, *a): return {}
    app = App(cfg, twitch=Off(), kick=Off(), youtube=Off(), notifier=notifier, start_chat=False)
    kai = next(s for s in cfg.streamers if s.name == "Kai Cenat")
    adin = next(s for s in cfg.streamers if s.name == "Adin Ross")
    chatting = LiveInfo("twitch", "x", "u", title="late night", category="Just Chatting")
    slots = LiveInfo("twitch", "x", "u", title="big wins", category="Slots & Casino")
    gta = LiveInfo("twitch", "x", "u", title="gta", category="Grand Theft Auto VI")
    assert not app.should_record(kai, chatting)                       # no campaign on: GTA 6 only, as before
    kai_campaign(app.campaigns)
    assert app.should_record(kai, chatting) and app.should_record(kai, gta)
    assert not app.should_record(kai, slots)                           # never gambling
    assert not app.should_record(adin, chatting)                       # no campaign for Adin
    kai_campaign(app.campaigns, any_game=False)
    assert not app.should_record(kai, chatting)                        # the brief limits it to GTA 6


def test_claude_gets_the_brief_only_when_a_campaign_is_live():
    from clipper.analyze import JUDGE_PROMPT
    from clipper.money import campaign_ctx
    base = dict(n=3, streamer="Kai Cenat", game="Just Chatting", title="t", max_clips=2, min_len=15, max_len=60,
                pre_roll=40, min_score=70)
    assert "paid campaign" not in JUDGE_PROMPT.format(campaign="", **base)
    c = {"id": "kai", "name": "Kai Cenat pool", "brief": "Only funny moments, no clips under 20 seconds"}
    text = JUDGE_PROMPT.format(campaign=campaign_ctx(c), **base)
    assert "Kai Cenat pool" in text and "no clips under 20 seconds" in text
    assert "no brief pasted" in campaign_ctx({"id": "x", "name": "X"})



# ── one clip, several campaigns (CORE + Lacy allow the same video in both) ──
def core_and_lacy(store):
    store.upsert({"id": "core", "name": "CORE pool", "streamers": ["StableRonaldo", "Lacy"], "active": True,
                  "platforms": ["tiktok", "instagram", "youtube"], "tags": "#CORE",
                  "url": "https://contentrewards.com/c/campaigns/core"})
    store.upsert({"id": "lacy", "name": "Lacy pool", "streamers": ["Lacy"], "active": True,
                  "platforms": ["tiktok", "instagram", "youtube", "x"], "tags": "#Lacy",
                  "url": "https://contentrewards.com/c/campaigns/lacy"})


def test_claude_decides_which_campaigns_a_moment_meets(cfg, notifier):
    from clipper.app import App

    class Off:
        def check(self, *a): return None
        def check_many(self, *a): return {}
    app = App(cfg, twitch=Off(), kick=Off(), youtube=Off(), notifier=notifier, start_chat=False)
    core_and_lacy(app.campaigns)
    ids = lambda cs: [c["id"] for c in cs]
    assert ids(app.pick_campaigns("Lacy", {"campaigns": ["core", "lacy", "made-up"]})) == ["core", "lacy"]
    assert ids(app.pick_campaigns("Lacy", {"campaigns": []})) == []           # meets none: posts normally
    assert ids(app.pick_campaigns("Lacy", {})) == ["lacy"]                    # no Claude: never assume 2 members
    assert ids(app.pick_campaigns("StableRonaldo", {})) == []
    assert "core" in campaign_ctx_text(app) and "#CORE" not in campaign_ctx_text(app)


def campaign_ctx_text(app):
    from clipper.money import campaign_ctx
    return campaign_ctx(app.campaigns.live_for("Lacy"))


def test_caption_always_names_the_streamer_and_merges_rules():
    cap = campaign_caption("he can't believe it 😭\n\n#gta6", [{"tags": "#CORE"}, {"tags": "#Lacy #CORE"}], "Lacy")
    assert cap.startswith("Lacy: he can't believe it") and cap.count("#CORE") == 1 and "#Lacy" in cap
    assert campaign_caption("Lacy loses it\n\n#lacy", [{"tags": "#Lacy"}], "Lacy").startswith("Lacy loses it")


def test_one_post_goes_to_both_campaigns_with_both_links(poster, store, db, pfm, notifier, tmp_path):
    core_and_lacy(store)
    cid = add(db, tmp_path, streamer="Lacy", caption="Lacy and Stable lose it", hashtags=["#lacy"],
              campaign="core,lacy")
    poster.tick()
    assert db.clip(cid)["status"] == "posted" and db.clip(cid)["campaign"] == "core,lacy"
    assert len(pfm.posts) == 1                                         # X is in the Lacy brief, so all four together
    cap = pfm.posts[0]["caption"]
    assert "#CORE" in cap and "#lacy" in cap.lower() and cap.startswith("Lacy and Stable")
    assert {r["campaign"] for r in db.all("SELECT campaign FROM posts WHERE clip_id=?", (cid,))} == {"core,lacy"}
    assert wait_for(lambda: notifier.names().count("campaign_submit") == 4)
    ping = next(c[1] for c in notifier.calls if c[0] == "campaign_submit")
    assert [n for n, _ in ping[1]["links"]] == ["CORE pool", "Lacy pool"]
    q = submit_queue(store, db)
    assert len(q) == 4 and [c["name"] for c in q[0]["campaigns"]] == ["CORE pool", "Lacy pool"]
    db.q("UPDATE posts SET submitted_at=?, views=1000", (time.time(),))
    rows = {r["id"]: r for r in campaign_rows(store, db)}
    assert rows["core"]["submitted"] == rows["lacy"]["submitted"] == 4


def test_clip_judged_to_meet_no_campaign_posts_plainly(poster, store, db, pfm, tmp_path):
    core_and_lacy(store)
    cid = add(db, tmp_path, streamer="Lacy", campaign="")
    poster.tick()
    assert db.clip(cid)["status"] == "posted" and not pfm.posts[0]["caption"].startswith("Lacy:")
    assert all(r["campaign"] is None for r in db.all("SELECT campaign FROM posts"))


# ── housekeeping: finished campaigns go, past-video-only briefs skip live clips, full disks stop recording ──
def test_finished_campaigns_are_removed(store):
    kai_campaign(store, ends="2026-11-30")
    assert store.prune(dt.date(2026, 11, 30)) == []
    assert store.prune(dt.date(2026, 12, 1)) == ["Kai Cenat pool"] and store.get("kai-cenat-pool") is None
    assert store.get("core-pool")                                      # undated campaigns stay


def test_past_video_campaigns_never_tag_live_clips(cfg, notifier):
    from clipper.app import App

    class Off:
        def check(self, *a): return None
        def check_many(self, *a): return {}
    app = App(cfg, twitch=Off(), kick=Off(), youtube=Off(), notifier=notifier, start_chat=False)
    app.campaigns.upsert({"id": "core-yt", "name": "CORE YouTube", "streamers": ["Lacy"], "active": True,
                          "platforms": ["youtube"], "past_videos_only": True})
    assert app.pick_campaigns("Lacy", {"campaigns": ["core-yt"]}) == []
    assert [c["id"] for c in app.pick_campaigns("Lacy", {"campaigns": ["core-yt"]}, vod=True)] == ["core-yt"]
    assert app.campaigns.for_row({"streamer": "Lacy", "campaign": "core-yt", "platform": "twitch"}) == []
    assert len(app.campaigns.for_row({"streamer": "Lacy", "campaign": "core-yt", "platform": "vod"})) == 1


def test_recording_pauses_when_the_disk_is_nearly_full(cfg, notifier, monkeypatch):
    import collections
    from clipper.app import App
    from clipper.platforms.base import LiveInfo

    class Off:
        def check(self, *a): return None
        def check_many(self, *a): return {}
    app = App(cfg, twitch=Off(), kick=Off(), youtube=Off(), notifier=notifier, start_chat=False)
    kai = next(s for s in cfg.streamers if s.name == "Kai Cenat")
    gta = LiveInfo("twitch", "x", "u", title="gta", category="Grand Theft Auto VI")
    Usage = collections.namedtuple("Usage", "total used free")
    monkeypatch.setattr("clipper.app.shutil.disk_usage", lambda p: Usage(1e12, 1e12, 5e9))
    assert not app.should_record(kai, gta) and not app.should_record(kai, gta)
    assert notifier.names().count("error") == 1                        # one warning, not one per check
    monkeypatch.setattr("clipper.app.shutil.disk_usage", lambda p: Usage(1e12, 5e11, 5e11))
    assert app.should_record(kai, gta)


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
