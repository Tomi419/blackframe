"""Stages 6-7: Discord review decisions, captions/hashtags, account configs, posting limits."""
import json
import time
import types

import pytest

import clipper.notify as nt
from clipper.db import DB
from clipper.poster import Poster


@pytest.fixture
def db(cfg):
    return DB(cfg.data_dir / "clipper.db")


@pytest.fixture(autouse=True)
def video_file(tmp_path):
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"\0" * 1024)
    CLIP_FILE[0] = str(f)
    return f


CLIP_FILE = ["/x.mp4"]


@pytest.fixture
def poster(cfg, db, notifier, pfm):
    p = Poster(cfg, db, notifier)
    p.api = pfm
    p.load_accounts()
    return p


def clip(db, **kw):
    base = dict(streamer="Kai Cenat", file=CLIP_FILE[0], preview="/p.mp4", score=80, hook="HOOK", caption="cap",
                hashtags=["#kaicenat", "#GTA6"], yt_title="", status="approved")
    base.update(kw)
    return db.add_clip(**base)


# ── Discord review ──
@pytest.fixture
def bot_notifier(cfg, monkeypatch):
    n = nt.Notifier(cfg)
    n.approvers = {"111111111111111111"}
    reacts = {}
    monkeypatch.setattr(n.bot, "me", lambda: {"id": "BOT"})
    monkeypatch.setattr(n.bot, "reactors", lambda ch, mid, emoji: reacts.get(emoji, set()))
    return n, reacts


def test_only_approver_reactions_count(bot_notifier):
    n, reacts = bot_notifier
    reacts["✅"] = {"BOT", "someone-else"}
    assert n.review_decision("m1") is None
    reacts["✅"] = {"BOT", "111111111111111111"}
    assert n.review_decision("m1") == "approved"


def test_reject_wins_over_approve(bot_notifier):
    n, reacts = bot_notifier
    reacts.update({"✅": {"111111111111111111"}, "❌": {"111111111111111111"}})
    assert n.review_decision("m1") == "rejected"


def test_discord_retries_after_rate_limit(monkeypatch):
    calls = []

    def request(method, url, **k):
        calls.append(url)
        if len(calls) == 1:
            return types.SimpleNamespace(status_code=429, json=lambda: {"retry_after": 0.01}, content=b"x")
        return types.SimpleNamespace(status_code=200, json=lambda: {"id": "1"}, content=b"x", text="")
    monkeypatch.setattr(nt.requests, "request", request)
    assert nt.DiscordBot("t").send("123", "hi") == {"id": "1"} and len(calls) == 2


def test_poster_applies_discord_verdicts(poster, db, notifier):
    a = clip(db, status="pending_review", discord_msg_id="m1")
    b = clip(db, status="pending_review", discord_msg_id="m2")
    notifier.verdicts = {"m1": "approved", "m2": "rejected"}
    poster.check_reviews()
    assert db.clip(a)["status"] == "approved" and db.clip(b)["status"] == "rejected"


# ── post content ──
def test_caption_dedupes_and_caps_hashtags(poster, db):
    c = db.clip(clip(db, hashtags=["#GTA6", "kai cenat", "#gta6", "#a", "#b", "#c", "#d", "#e", "#f", "#g"]))
    text = poster._caption(c, ["#kaicenat"])
    tags = text.split("\n\n")[1].split()
    assert text.startswith("cap\n\n") and len(tags) == 10
    assert len({t.lower() for t in tags}) == len(tags) and "#kaicenat" in tags


def test_youtube_gets_a_title_others_dont(poster, db):
    c = db.clip(clip(db, yt_title="", hook="X" * 120))
    yt = poster._account_config("youtube", "spc_yt", c)
    tt = poster._account_config("tiktok", "spc_tt", c)
    assert len(yt["configuration"]["title"]) <= 95 and yt["configuration"]["privacy_status"] == "public"
    assert "title" not in tt["configuration"] and tt["configuration"]["privacy_status"] == "public"
    ig = poster._account_config("instagram", "spc_ig", c)
    assert ig["configuration"]["placement"] == "reels"


# ── limits ──
def test_daily_limit_and_spacing_are_enforced(poster, db, pfm, cfg):
    poster.result_polls = 0
    clip(db, score=90)
    clip(db, score=70)
    poster.tick()
    assert len(pfm.posts) == 1 and pfm.posts[0]["ids"] == ["spc_tt", "spc_ig", "spc_yt", "spc_x"]
    poster.tick()                                             # inside the 35-min gap
    assert len(pfm.posts) == 1
    cfg.raw["posting"]["min_minutes_between_posts"] = 0
    poster.tick()
    assert len(pfm.posts) == 2
    cfg.raw["posting"]["max_posts_per_day_per_account"] = 2
    clip(db, score=60)
    poster.tick()
    assert len(pfm.posts) == 2                                # daily cap reached


def test_highest_score_posts_first(poster, db, pfm):
    poster.result_polls = 0
    clip(db, score=50, hook="low")
    clip(db, score=95, hook="high")
    poster.tick()
    assert pfm.posts[0]["confs"][2]["configuration"]["title"] == "high"


def test_stale_clips_expire(poster, db):
    old = clip(db, created_at=time.time() - 13 * 3600)
    poster.tick()
    assert db.clip(old)["status"] == "expired"


def test_db_hashtags_round_trip(db):
    cid = clip(db, hashtags=["#a", "#b"])
    assert json.loads(db.clip(cid)["hashtags"]) == ["#a", "#b"]


# ── X ──
def test_x_caption_fits_280_with_whole_hashtags(poster, db):
    from clipper.poster import x_caption
    c = db.clip(clip(db, caption="C" * 250, hashtags=["#gta6", "#kaicenat", "#fyp"]))
    x = poster._account_config("x", "spc_x", c)["configuration"]["caption"]
    assert len(x) <= 280 and x.startswith("C" * 250) and "#gta6" in x and not x.endswith("#")
    assert x_caption("short\n\n#a #b") == "short\n\n#a #b"
    assert len(x_caption("Z" * 400)) == 280


def test_each_platform_gets_the_hashtags_it_rewards(poster, db):
    import re as _re
    c = db.clip(clip(db, caption="Kai finds the cops in GTA 6\nWould you have run?",
                     hashtags=["#GTA6", "#KaiCenat", "#copchase", "#fyp", "#viral", "#gtavi", "#ps5", "#wild"]))
    n = {pl: len(_re.findall(r"#\w+", poster._account_config(pl, "a", c)["configuration"]["caption"]))
         for pl in ("instagram", "tiktok", "youtube", "x")}
    assert n == {"instagram": 5, "tiktok": 5, "youtube": 3, "x": 2}
    ig = poster._account_config("instagram", "a", c)["configuration"]["caption"]
    assert ig.startswith("Kai finds the cops in GTA 6\nWould you have run?") and "#fyp" not in ig \
        and "#viral" not in ig and ig.split()[-5:][0].lower() == "#gta6"            # most important tags kept first
    assert "disclose_branded_content" not in poster._account_config("tiktok", "a", c)["configuration"]


def test_campaign_posts_keep_required_tags_and_get_tiktoks_paid_label(poster, db):
    import re as _re
    c = db.clip(clip(db, caption="Lacy robs a store in GTA 6",
                     hashtags=["#GTA6", "#Lacy", "#robbery", "#gtavi", "#heist", "#ps5"]))
    camp = {"camps": [{"id": "lacy", "name": "Lacy", "disclosure": "#ad", "tags": "#Lacy #FaZe", "platforms": []}]}
    tt = poster._account_config("tiktok", "a", c, camp)["configuration"]
    ig = poster._account_config("instagram", "a", c, camp)["configuration"]["caption"]
    x = poster._account_config("x", "a", c, camp)["configuration"]["caption"]
    assert tt["disclose_branded_content"] is True and tt["caption"].startswith("#ad ")
    tags = [t.lower() for t in _re.findall(r"#\w+", ig)]
    assert len(tags) == 5 and {"#ad", "#lacy", "#faze"} <= set(tags)
    assert {"#ad", "#lacy", "#faze"} <= {t.lower() for t in _re.findall(r"#\w+", x)}   # required beats X's 2


def test_gta_hashtags_only_go_on_gta_clips(poster, db):
    c = db.clip(clip(db, hook="DAD WAS SURE IT WAS VEGAS", caption="cap", hashtags=["#StableRonaldo"]))
    cap = poster._account_config("tiktok", "a", c)["configuration"]["caption"].lower()
    assert "#gta" not in cap and "#stableronaldo" in cap


def test_youtube_title_has_no_hashtags(poster, db):
    c = db.clip(clip(db, yt_title="Kai Cenat Meets the Cops in GTA 6 #shorts #gta6"))
    assert poster._account_config("youtube", "a", c)["configuration"]["title"] == "Kai Cenat Meets the Cops in GTA 6"


# ── failed platforms can be posted again; results never keep login tokens ──
def test_results_are_summarised_without_tokens():
    from clipper.poster import result_error, summarise_results
    r = {"social_account_id": "spc_tt", "success": False, "error": "Failed to post to TikTok",
         "details": {"requests": [{"createMediaRequest": {"access_token": "SECRET", "caption": "x"}},
                                  {"publishStatus": {"error": "spam_risk_too_many_posts"}}]}}
    s = summarise_results([r])
    assert "SECRET" not in json.dumps(s) and s[0]["error"].startswith("Failed to post to TikTok")
    assert "spam_risk_too_many_posts" in result_error(r)


def test_repost_only_goes_where_it_failed(cfg, tmp_path, notifier):
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = FakePFM(), 0.01
    p.load_accounts()
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    cid = db.add_clip(streamer="StableRonaldo", file=str(f), preview=str(f), hook="H", caption="c", hashtags=[],
                      status="posted", duration=30)
    db.log_post(cid, "spc_tt", "tiktok", "", False, "Failed to post to TikTok")
    db.log_post(cid, "spc_ig", "instagram", "https://ig/1", True)
    (cfg.data_dir / "repost_requests.json").write_text(json.dumps([cid]))
    p._take_repost_requests()
    assert not (cfg.data_dir / "repost_requests.json").exists()
    assert len(p.api.posts) == 1 and sorted(p.api.posts[0]["ids"]) == ["spc_tt", "spc_x", "spc_yt"]
    rows = db.all("SELECT platform, ok FROM posts WHERE clip_id=?", (cid,))
    assert sorted((r["platform"], r["ok"]) for r in rows) == [("instagram", 1), ("tiktok", 1), ("x", 1),
                                                              ("youtube", 1)]
    assert p.repost_failed(cid) == []                                   # nothing left to retry


def test_gta_clips_post_before_other_clips(cfg, tmp_path, notifier):
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = FakePFM(), 0.01
    p.load_accounts()
    chat = db.start_session("Adin Ross", "kick", "s1", "talking", "Just Chatting")
    gta = db.start_session("Adin Ross", "kick", "s2", "gta rp", "Grand Theft Auto VI")
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    other = db.add_clip(session_id=chat, streamer="Adin Ross", file=str(f), preview=str(f), hook="A", caption="c",
                        hashtags=[], status="approved", score=90, duration=30)
    g = db.add_clip(session_id=gta, streamer="Adin Ross", file=str(f), preview=str(f), hook="B", caption="c",
                    hashtags=[], status="approved", score=60, duration=30)
    p.tick()
    assert db.clip(g)["status"] == "posted" and db.clip(other)["status"] == "approved"


def test_claude_reply_that_is_not_json_is_asked_again(monkeypatch, tmp_path):
    from clipper import analyze as an
    replies = iter(['{"clips":[{"candidate_id":1,"hook":"bad "quote""}]}',
                    '{"clips":[],"skipped":[{"candidate_id":1,"why":"dull"}]}'])

    class R:
        def __init__(self, t): self.t = t
        def raise_for_status(self): pass
        def json(self): return {"content": [{"type": "text", "text": self.t}], "stop_reason": "end_turn"}
    calls = []
    monkeypatch.setattr(an.requests, "post", lambda *a, **k: calls.append(1) or R(next(replies)))
    cand = [{"id": 1, "win_s": 0, "win_e": 30, "peak": 10, "audio_z": 2, "chat_mult": 1, "chat_sample": [], "words": []}]
    ctx = dict(streamer="S", game="GTA 6", title="t", max_clips=2, min_len=15, max_len=60, pre_roll=40)
    assert an.judge_with_claude("k", "m", ctx, cand, False, tmp_path / "v.mp4") == []
    assert len(calls) == 2


def test_gta_clips_post_past_the_daily_cap_but_others_wait(cfg, tmp_path, notifier):
    import time as _t
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = FakePFM(), 0.01
    p.load_accounts()
    for plat, accs in p.accounts.items():                              # every account is at its cap, 2 hours ago
        for a in accs:
            for _ in range(cfg["posting"]["max_posts_per_day_per_account"]):
                db.log_post(0, a["id"], plat, "https://x", True)
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 7200,))
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    chat = db.start_session("Lacy", "twitch", "s1", "talk", "Just Chatting")
    gta = db.start_session("Lacy", "twitch", "s2", "gta", "Grand Theft Auto VI")
    other = db.add_clip(session_id=chat, streamer="Lacy", file=str(f), preview=str(f), hook="A", caption="c",
                        hashtags=[], status="approved", score=90, duration=30)
    p.tick()
    assert db.clip(other)["status"] == "approved"                       # capped
    g = db.add_clip(session_id=gta, streamer="Lacy", file=str(f), preview=str(f), hook="B", caption="c",
                    hashtags=[], status="approved", score=60, duration=30)
    p.tick()
    assert db.clip(g)["status"] == "posted"                             # GTA 6 goes through anyway
    cfg.raw["posting"]["gta_ignores_daily_cap"] = False
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 7200,))
    g2 = db.add_clip(session_id=gta, streamer="Lacy", file=str(f), preview=str(f), hook="C", caption="c",
                     hashtags=[], status="approved", score=60, duration=30)
    p.tick()
    assert db.clip(g2)["status"] == "approved"                          # switched off: capped like the rest


def test_a_clip_waits_until_every_platform_is_free_then_posts_to_all(cfg, tmp_path, notifier):
    import time as _t
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = FakePFM(), 0.01
    p.load_accounts()
    db.log_post(0, "spc_tt", "tiktok", "https://t", True)               # TikTok posted 5 minutes ago
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 300,))
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    cid = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="H", caption="c", hashtags=[],
                      status="approved", score=70, duration=30)
    p.tick()
    assert db.clip(cid)["status"] == "approved" and p.api.posts == []   # waits for TikTok, doesn't half-post
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 3600,))
    p.tick()
    assert db.clip(cid)["status"] == "posted" and sorted(p.api.posts[0]["ids"]) == ["spc_ig", "spc_tt", "spc_x", "spc_yt"]


def test_repost_also_fills_platforms_a_clip_never_reached(cfg, tmp_path, notifier):
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = FakePFM(), 0.01
    p.load_accounts()
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    cid = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="H", caption="c", hashtags=[],
                      status="posted", duration=30)
    db.log_post(cid, "spc_x", "x", "https://x/1", True)
    assert sorted(p.repost_failed(cid)) == ["instagram", "tiktok", "youtube"]


def test_after_a_restart_links_are_collected_and_stuck_clips_freed(cfg, tmp_path, notifier):
    import time as _t
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    sent = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="H", caption="c", hashtags=[],
                       status="posted", duration=30)
    fake = FakePFM()
    fake.create_post("c", [], ["spc_tt"], {}, "x")                      # what the last run had sent
    db.log_post(sent, "spc_tt", "tiktok", "", True, "pending", pfm_post_id="sp_1")
    stuck = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="S", caption="c", hashtags=[],
                        status="posting", duration=30)
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = fake, 0.01
    p.load_accounts()
    p.recover()
    assert db.clip(stuck)["status"] == "approved"                       # nothing was sent: back in the queue
    deadline = _t.time() + 5
    while _t.time() < deadline and db.all("SELECT url FROM posts WHERE clip_id=?", (sent,))[0]["url"] == "":
        _t.sleep(0.02)
    assert db.all("SELECT url FROM posts WHERE clip_id=?", (sent,))[0]["url"].startswith("https://")


def test_youtube_upload_limit_pauses_youtube_and_it_catches_up_gta_first(cfg, tmp_path, notifier):
    import time as _t
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = FakePFM(), 0.01
    p.load_accounts()
    yt = next(a for a in p.accounts["youtube"])
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    # YouTube refuses an upload: the limit is spotted and YouTube is paused
    other = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="JUST CHATTING", caption="c",
                        hashtags=[], status="posted", score=90, duration=30)
    gta = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="LACY IN GTA 6", caption="c",
                      hashtags=[], status="posted", score=60, duration=30)
    for c in (other, gta):
        db.set_clip(c, posted_at=_t.time() - 600)
        for acc, plat in (("spc_tt", "tiktok"), ("spc_ig", "instagram"), ("spc_x", "x")):
            db.log_post(c, acc, plat, "https://ok", True)       # already live everywhere else
        db.log_post(c, yt["id"], "youtube", "", True, "pending", pfm_post_id="sp_x")
    db.q("UPDATE posts SET posted_at=? WHERE ok=1 AND error=''", (_t.time() - 7200,))
    p.api.results = lambda pid: [{"social_account_id": yt["id"], "success": False,
                                  "error": "400 The user has exceeded the number of videos they may upload. "
                                           "uploadLimitExceeded"}]
    p._collect(db.clip(gta), "sp_x", [("youtube", yt)])
    assert p.youtube_blocked_until() > _t.time()
    db.q("UPDATE posts SET ok=0 WHERE platform='youtube'")
    # while paused, a new clip still goes everywhere else at once
    new = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="NEW GTA 6 CLIP", caption="c",
                      hashtags=[], status="approved", score=70, duration=30)
    p.tick()
    assert db.clip(new)["status"] == "posted" and sorted(p.api.posts[-1]["ids"]) == ["spc_ig", "spc_tt", "spc_x"]
    # pause over: YouTube catches up one clip at a time, GTA 6 before a higher-scored non-GTA clip
    del p.api.results                                                   # YouTube accepts uploads again
    st = json.loads((cfg.data_dir / "platform_limits.json").read_text())
    st["paused"]["youtube"] = 0
    (cfg.data_dir / "platform_limits.json").write_text(json.dumps(st))
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 3600,))
    order = []
    for _ in range(3):
        n = len(p.api.posts)
        p.tick()
        assert len(p.api.posts) == n + 1 and p.api.posts[-1]["ids"] == [yt["id"]]
        order.append(p.api.posts[-1]["ext"])
        db.q("UPDATE posts SET posted_at=?", (_t.time() - 3600,))
    _t.sleep(0.3)                                                       # let the link collectors finish
    assert order[2] == f"clip-{other}" and {order[0], order[1]} == {f"clip-{gta}", f"clip-{new}"}
    assert p.youtube_backlog() == []


def test_youtube_daily_limit_setting_holds_clips_back_for_youtube_only(cfg, tmp_path, notifier):
    import time as _t
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    cfg["posting"]["youtube_max_uploads_per_day"] = 2
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = FakePFM(), 0.01
    p.load_accounts()
    for _ in range(2):
        db.log_post(0, "spc_yt", "youtube", "https://yt", True)
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 3600,))
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    first = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="GTA 6 ONE", caption="c", hashtags=[],
                        status="approved", score=70, duration=30)
    p.tick()        # a GTA clip skips the daily cap, but never YouTube's own limit
    assert db.clip(first)["status"] == "posted" and sorted(p.api.posts[0]["ids"]) == ["spc_ig", "spc_tt", "spc_x"]
    assert [c["id"] for c in p.youtube_backlog()] == [first]
    db.q("UPDATE posts SET posted_at=? WHERE platform='youtube'", (_t.time() - 90000,))   # a day later
    db.q("UPDATE posts SET posted_at=? WHERE platform!='youtube'", (_t.time() - 3600,))
    p.tick()
    assert p.api.posts[-1]["ids"] == ["spc_yt"] and p.youtube_backlog() == []


def test_tiktok_daily_cap_and_one_off_failures_are_caught_up_automatically(cfg, tmp_path, notifier):
    import time as _t
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = FakePFM(), 0.01
    p.load_accounts()
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    # TikTok refuses with its daily-cap code: TikTok pauses, the others carry on
    a = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="GTA 6 A", caption="c", hashtags=[],
                    status="posted", score=70, duration=30)
    db.set_clip(a, posted_at=_t.time() - 600)
    for acc, plat in (("spc_ig", "instagram"), ("spc_yt", "youtube"), ("spc_x", "x")):
        db.log_post(a, acc, plat, "https://ok", True)           # already live everywhere else
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 7200,))
    db.log_post(a, "spc_tt", "tiktok", "", True, "pending", pfm_post_id="sp_t")
    p.api.results = lambda pid: [{"social_account_id": "spc_tt", "success": False, "error": "Failed to post to TikTok",
                                  "details": {"requests": [{"postRequest": {"error": {
                                      "code": "spam_risk_too_many_posts",
                                      "message": "The daily post cap from the API is reached"}}}]}}]
    p._collect(db.clip(a), "sp_t", [("tiktok", p.accounts["tiktok"][0])])
    assert p.paused_until("tiktok") > _t.time() and p.paused_until("youtube") == 0
    assert "spam_risk_too_many_posts" in db.all("SELECT error FROM posts WHERE clip_id=? AND platform='tiktok'", (a,))[0]["error"]
    new = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="GTA 6 B", caption="c", hashtags=[],
                      status="approved", score=80, duration=30)
    p.tick()
    assert sorted(p.api.posts[-1]["ids"]) == ["spc_ig", "spc_x", "spc_yt"]       # no TikTok while paused
    # a plain one-off failure: retried after 15 minutes, at most 3 times
    del p.api.results
    st = json.loads((cfg.data_dir / "platform_limits.json").read_text())
    st["paused"]["tiktok"] = 0
    (cfg.data_dir / "platform_limits.json").write_text(json.dumps(st))
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 3600,))
    p.tick()
    assert p.api.posts[-1]["ids"] == ["spc_tt"] and p.api.posts[-1]["ext"] == f"clip-{new}"   # best score first
    _t.sleep(0.2)
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 3600,))
    p.tick()
    assert p.api.posts[-1]["ids"] == ["spc_tt"] and p.api.posts[-1]["ext"] == f"clip-{a}"
    _t.sleep(0.2)
    assert p.backlog("tiktok") == []


def test_a_failing_post_is_retried_three_times_then_left(cfg, tmp_path, notifier):
    import time as _t
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = FakePFM(), 0.01
    p.load_accounts()
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    c = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="GTA 6", caption="c", hashtags=[],
                    status="posted", score=70, duration=30)
    db.set_clip(c, posted_at=_t.time() - 600)
    db.log_post(c, "spc_tt", "tiktok", "", False, "Failed to post to TikTok")
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 60,))
    assert p.backlog("tiktok")[0].get("_not_yet")          # tried a minute ago: wait before retrying
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 3600,))
    assert not p.backlog("tiktok")[0].get("_not_yet")
    for _ in range(2):
        db.log_post(c, "spc_tt", "tiktok", "", False, "Failed to post to TikTok")
    assert p.backlog("tiktok") == []                       # three real failures: stop retrying


def test_results_from_separate_posts_of_one_clip_are_kept(cfg, tmp_path, notifier):
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = FakePFM(), 0.01
    p.load_accounts()
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    c = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="H", caption="c", hashtags=[],
                    status="posted", duration=30)
    p.api.results = lambda pid: [{"social_account_id": "spc_tt" if pid == "a" else "spc_x", "success": pid != "a",
                                  "error": "Failed to post to TikTok" if pid == "a" else None,
                                  "platform_data": {"url": "https://x/1"} if pid != "a" else {}}]
    p._collect(db.clip(c), "a", [("tiktok", p.accounts["tiktok"][0])])
    p._collect(db.clip(c), "b", [("x", p.accounts["x"][0])])
    kept = {r["social_account_id"] for r in json.loads(db.clip(c)["results"])}
    assert kept == {"spc_tt", "spc_x"}


def test_the_same_moment_is_never_posted_twice(cfg, tmp_path, notifier):
    import time as _t
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = FakePFM(), 0.01
    p.load_accounts()
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    now = _t.time()
    first = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="GTA 6 A", caption="c", hashtags=[],
                        status="posted", score=70, duration=40, session_id=7, wall_start=now - 1000)
    again = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="GTA 6 B", caption="c", hashtags=[],
                        status="approved", score=75, duration=40, session_id=7, wall_start=now - 990)
    other = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="GTA 6 C", caption="c", hashtags=[],
                        status="approved", score=60, duration=40, session_id=7, wall_start=now - 500)
    assert p.same_moment(db.clip(again)) == first and p.same_moment(db.clip(other)) is None
    p.tick()
    assert db.clip(again)["status"] == "rejected" and db.clip(other)["status"] == "posted"


def test_tiktok_profile_link_is_swapped_for_the_video_link(cfg, tmp_path, notifier):
    import time as _t
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    fake = FakePFM()
    p.api, p.result_poll_s, p.tiktok_link_tries = fake, 0.01, 2
    p.load_accounts()
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    c = db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook="H", caption="c", hashtags=[],
                    status="posted", duration=30)
    db.log_post(c, "spc_tt", "tiktok", "", True, "pending", pfm_post_id="sp_9")
    fake.results = lambda pid: [{"social_account_id": "spc_tt", "success": True,
                                 "platform_data": {"url": "https://www.tiktok.com/@blackframe.kingdom"}}]
    fake.feeds["spc_tt"] = [{"url": "https://www.tiktok.com/@blackframe.kingdom/video/111",
                             "posted_at": _t.time() - 5000},                      # an older video
                            {"url": "https://www.tiktok.com/@blackframe.kingdom/video/222",
                             "posted_at": _t.time()}]
    camp = {"id": "lacy", "name": "Lacy", "camps": [{"id": "lacy"}], "links": []}
    p._collect(db.clip(c), "sp_9", [("tiktok", p.accounts["tiktok"][0])], camp)
    assert db.all("SELECT url FROM posts WHERE clip_id=?", (c,))[0]["url"].endswith("/video/222")
    assert [a for n, a in notifier.calls if n == "campaign_submit"][0][3].endswith("/video/222")


def test_instagram_cap_holds_extra_clips_back_for_instagram_only(cfg, tmp_path, notifier):
    import time as _t
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    cfg.update_settings({"posting.platform_daily_limits.instagram": 2})
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = FakePFM(), 0.01
    p.load_accounts()
    assert p.daily_limit("instagram") == 2 and p.daily_limit("tiktok") == 15
    f = tmp_path / "c.mp4"
    f.write_bytes(b"\0" * 100)
    ids = [db.add_clip(streamer="Lacy", file=str(f), preview=str(f), hook=f"GTA 6 {i}", caption="c", hashtags=[],
                       status="approved", score=60 + i, duration=30) for i in range(3)]
    for _ in range(3):
        p.tick()
        db.q("UPDATE posts SET posted_at=posted_at-3600")
    assert all(db.clip(i)["status"] == "posted" for i in ids)              # nothing is held back elsewhere
    ig = db.all("SELECT clip_id FROM posts WHERE platform='instagram' AND ok=1")
    assert len(ig) == 2 and [c["id"] for c in p.backlog("instagram")] == [ids[0]]   # the lowest score waits


def test_network_down_upload_goes_back_in_the_queue_not_failed(poster, db, pfm):
    from clipper.poster import UploadNetworkError

    def down(*a, **k):
        raise UploadNetworkError("upload failed 3 times, network: Max retries exceeded")
    pfm.upload = down
    cid = clip(db)
    poster.publish(db.clip(cid), [(p, a) for p, accs in poster.accounts.items() for a in accs])
    c = db.clip(cid)
    assert c["status"] == "approved" and "network retry 1" in c["results"]
    for _ in range(3):
        poster.publish(db.clip(cid), [(p, a) for p, accs in poster.accounts.items() for a in accs])
    assert db.clip(cid)["status"] == "failed"                                    # gives up after 3 retries


def test_discord_outage_backs_off_instead_of_logging_every_clip(bot_notifier, monkeypatch, caplog):
    import requests
    n, _ = bot_notifier
    calls = []

    def boom(*a):
        calls.append(1)
        raise requests.ConnectionError("Max retries exceeded")
    monkeypatch.setattr(n.bot, "reactors", boom)
    for i in range(50):
        assert n.review_decision(f"m{i}") is None
    assert len(calls) == 1                                                       # then paused
    assert sum("Discord unreachable" in r.message for r in caplog.records) == 1


def test_a_clip_whose_video_is_gone_does_not_block_catch_up(cfg, tmp_path, notifier):
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    p.api = FakePFM()
    p.load_accounts()
    f = tmp_path / "ok.mp4"
    f.write_bytes(b"\0" * 100)
    now = time.time()
    gone = db.add_clip(streamer="Kai Cenat", file=str(tmp_path / "deleted.mp4"), hook="H", status="posted",
                       score=99, duration=30, created_at=now, posted_at=now)
    ok = db.add_clip(streamer="Kai Cenat", file=str(f), hook="H", status="posted", score=70, duration=30,
                     created_at=now, posted_at=now)
    for cid in (gone, ok):
        db.log_post(cid, "spc_tt", "tiktok", "https://tt/1", True)
    assert [c["id"] for c in p.backlog("youtube")] == [ok]


def test_upload_retries_a_502_but_not_a_400(monkeypatch):
    import requests
    import clipper.poster as ps
    api = ps.PostForMe("k")
    seen = []

    def post(url, headers=None, json=None, timeout=None):
        seen.append(1)
        code = statuses.pop(0)
        r = requests.Response()
        r.status_code, r.url = code, url
        r._content = b'{"upload_url": "u", "media_url": "m"}'
        return r
    monkeypatch.setattr(ps.requests, "post", post)
    monkeypatch.setattr(ps.requests, "put", lambda *a, **k: types.SimpleNamespace(raise_for_status=lambda: None))
    monkeypatch.setattr(ps.time, "sleep", lambda s: None)
    f = __import__("pathlib").Path(CLIP_FILE[0])
    statuses = [502, 502, 200]
    assert api.upload(f) == "m" and len(seen) == 3
    statuses, seen[:] = [502, 502, 502], []
    with pytest.raises(ps.UploadNetworkError):
        api.upload(f)
    statuses, seen[:] = [400], []
    with pytest.raises(requests.HTTPError):
        api.upload(f)
    assert len(seen) == 1


QUOTA_AFTER_INSERT = ("Failed to post to Youtube: The request cannot be completed because you have exceeded your "
                      "<a href=\"/youtube/v3/getting-started#quota\">quota</a>.")
NOT_STARTED = ("Failed to post to Youtube: Failed to start YouTube resumable upload session: 400 Bad Request. "
               "uploadLimitExceeded")


def test_unclear_youtube_error_is_never_retried_so_no_duplicate_shorts(poster, db):
    import time as _t
    c = clip(db, status="posted", hook="KAI GTA 6 RACE")
    db.set_clip(c, posted_at=_t.time() - 3600)
    db.log_post(c, "spc_yt", "youtube", "", False, QUOTA_AFTER_INSERT)
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 7200,))
    assert poster.maybe_posted("youtube", QUOTA_AFTER_INSERT)
    assert [x["id"] for x in poster.backlog("youtube")] == []              # the video may already be up
    assert "youtube" not in poster.repost_failed(c)                         # manual repost skips YouTube too


def test_youtube_error_before_upload_is_still_retried_but_at_most_three_times(poster, db):
    import time as _t
    assert not poster.maybe_posted("youtube", NOT_STARTED)
    c = clip(db, status="posted")
    db.set_clip(c, posted_at=_t.time() - 3600)
    db.log_post(c, "spc_yt", "youtube", "", False, NOT_STARTED)
    db.q("UPDATE posts SET posted_at=?", (_t.time() - 7200,))
    assert [x["id"] for x in poster.backlog("youtube")] == [c]
    for _ in range(2):
        db.log_post(c, "spc_yt", "youtube", "", False, NOT_STARTED)
    assert poster.backlog("youtube") == []                                 # three tries in all, then stop


def test_unclear_error_finds_the_upload_on_the_channel_and_records_it(cfg, tmp_path, notifier):
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    fake = FakePFM()
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = fake, 0.01
    p.load_accounts()
    c = clip(db, status="posted", yt_title="Kai Cenat's GTA 6 Race Ends in a 5-Star Wasted 😭")
    db.log_post(c, "spc_yt", "youtube", "", True, "pending", pfm_post_id="sp_q")
    fake.results = lambda pid: [{"social_account_id": "spc_yt", "success": False, "error": QUOTA_AFTER_INSERT}]
    fake.feeds["spc_yt"] = [{"url": "https://www.youtube.com/shorts/OLD", "title": "Something else"},
                            {"url": "https://www.youtube.com/shorts/NEW",
                             "title": "Kai Cenat's GTA 6 Race Ends in a 5-Star Wasted 😭"}]
    p._collect(db.clip(c), "sp_q", [("youtube", p.accounts["youtube"][0])])
    row = db.all("SELECT ok, url FROM posts WHERE clip_id=?", (c,))[0]
    assert row["ok"] == 1 and row["url"].endswith("/NEW")
    assert not [a for n, a in notifier.calls if n == "error" and "NOT be retried" in str(a)]


def test_unclear_error_with_nothing_found_warns_once_and_is_left_alone(cfg, tmp_path, notifier):
    from clipper.db import DB
    from clipper.poster import Poster
    from conftest import FakePFM
    db = DB(cfg.data_dir / "clipper.db")
    fake = FakePFM()
    p = Poster(cfg, db, notifier)
    p.api, p.result_poll_s = fake, 0.01
    p.load_accounts()
    c = clip(db, status="posted", yt_title="Unique title here")
    db.log_post(c, "spc_yt", "youtube", "", True, "pending", pfm_post_id="sp_q")
    fake.results = lambda pid: [{"social_account_id": "spc_yt", "success": False, "error": QUOTA_AFTER_INSERT}]
    p._collect(db.clip(c), "sp_q", [("youtube", p.accounts["youtube"][0])])
    assert [a for n, a in notifier.calls if n == "error" and "NOT be retried" in str(a)]
    assert p.backlog("youtube") == []


def test_youtube_never_gets_a_second_video_with_the_same_title(poster, db):
    first = clip(db, status="posted", yt_title="Kai Cenat GTA 6 motorcycle chase with cops 🚨")
    db.log_post(first, "spc_yt", "youtube", "https://www.youtube.com/watch?v=AAAAAAAAAAA", True)
    again = clip(db, yt_title="Kai Cenat GTA 6 motorcycle chase with cops 🚨")
    poster.publish(db.clip(again), [(p, a) for p, accs in poster.accounts.items() for a in accs])
    sent = [i for post in poster.api.posts for i in post["ids"]]
    assert "spc_yt" not in sent and "spc_tt" in sent                     # everything else still posts
    assert db.all("SELECT error FROM posts WHERE clip_id=? AND platform='youtube'", (again,))[0]["error"] \
        .startswith("skipped: same title")


def test_youtube_upload_skipped_when_the_video_is_already_on_the_channel(poster, db):
    c = clip(db, yt_title="Lacy Tries to Pet an Alligator in GTA 6 😭")
    poster.api.feeds["spc_yt"] = [{"url": "https://www.youtube.com/shorts/VlmWDNUf10o",
                                   "title": "Lacy Tries to Pet an Alligator in GTA 6 😭"}]
    poster.publish(db.clip(c), [("youtube", poster.accounts["youtube"][0])])
    assert poster.api.posts == []
    row = db.all("SELECT ok, url FROM posts WHERE clip_id=?", (c,))[0]
    assert row["ok"] == 1 and row["url"].endswith("VlmWDNUf10o")


def test_a_clip_with_a_pending_or_unclear_youtube_post_is_not_uploaded_again(poster, db):
    c = clip(db, status="posted", yt_title="Unique one")
    db.log_post(c, "spc_yt", "youtube", "", False, QUOTA_AFTER_INSERT)
    poster.publish(db.clip(c), [("youtube", poster.accounts["youtube"][0])])
    assert poster.api.posts == []
