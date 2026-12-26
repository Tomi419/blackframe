"""Discord review and the poster: retries, duplicates, links, restarts."""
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
    base = dict(streamer="Blackframe", file=CLIP_FILE[0], preview="/p.mp4", score=80, kind="post", hook="HOOK", caption="cap",
                hashtags=["#one", "#two"], yt_title="", status="approved")
    base.update(kw)
    return db.add_clip(**base)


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


def test_db_hashtags_round_trip(db):
    cid = clip(db, hashtags=["#a", "#b"])
    assert json.loads(db.clip(cid)["hashtags"]) == ["#a", "#b"]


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
    cid = db.add_clip(streamer="Blackframe", file=str(f), preview=str(f), hook="H", caption="c", hashtags=[],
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
    cid = db.add_clip(streamer="Blackframe", file=str(f), preview=str(f), hook="H", caption="c", hashtags=[],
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
    sent = db.add_clip(streamer="Blackframe", file=str(f), preview=str(f), hook="H", caption="c", hashtags=[],
                       status="posted", duration=30)
    fake = FakePFM()
    fake.create_post("c", [], ["spc_tt"], {}, "x")                      # what the last run had sent
    db.log_post(sent, "spc_tt", "tiktok", "", True, "pending", pfm_post_id="sp_1")
    stuck = db.add_clip(streamer="Blackframe", file=str(f), preview=str(f), hook="S", caption="c", hashtags=[],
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
    c = db.add_clip(streamer="Blackframe", file=str(f), preview=str(f), hook="H", caption="c", hashtags=[],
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
    c = db.add_clip(streamer="Blackframe", file=str(f), preview=str(f), hook="H", caption="c", hashtags=[],
                    status="posted", duration=30)
    p.api.results = lambda pid: [{"social_account_id": "spc_tt" if pid == "a" else "spc_x", "success": pid != "a",
                                  "error": "Failed to post to TikTok" if pid == "a" else None,
                                  "platform_data": {"url": "https://x/1"} if pid != "a" else {}}]
    p._collect(db.clip(c), "a", [("tiktok", p.accounts["tiktok"][0])])
    p._collect(db.clip(c), "b", [("x", p.accounts["x"][0])])
    kept = {r["social_account_id"] for r in json.loads(db.clip(c)["results"])}
    assert kept == {"spc_tt", "spc_x"}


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
    c = db.add_clip(streamer="Blackframe", file=str(f), preview=str(f), hook="H", caption="c", hashtags=[],
                    status="posted", duration=30)
    db.log_post(c, "spc_tt", "tiktok", "", True, "pending", pfm_post_id="sp_9")
    fake.results = lambda pid: [{"social_account_id": "spc_tt", "success": True,
                                 "platform_data": {"url": "https://www.tiktok.com/@example.account"}}]
    fake.feeds["spc_tt"] = [{"url": "https://www.tiktok.com/@example.account/video/111",
                             "posted_at": _t.time() - 5000},                      # an older video
                            {"url": "https://www.tiktok.com/@example.account/video/222",
                             "posted_at": _t.time()}]
    p._collect(db.clip(c), "sp_9", [("tiktok", p.accounts["tiktok"][0])])
    assert db.all("SELECT url FROM posts WHERE clip_id=?", (c,))[0]["url"].endswith("/video/222")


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
    gone = db.add_clip(streamer="Blackframe", file=str(tmp_path / "deleted.mp4"), hook="H", status="posted",
                       score=99, duration=30, created_at=now, posted_at=now)
    ok = db.add_clip(streamer="Blackframe", file=str(f), hook="H", status="posted", score=70, duration=30,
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
    c = clip(db, status="posted", hook="ONE HABIT")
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
    c = clip(db, status="posted", yt_title="The One Habit That Fixed My Mornings 😭")
    db.log_post(c, "spc_yt", "youtube", "", True, "pending", pfm_post_id="sp_q")
    fake.results = lambda pid: [{"social_account_id": "spc_yt", "success": False, "error": QUOTA_AFTER_INSERT}]
    fake.feeds["spc_yt"] = [{"url": "https://www.youtube.com/shorts/OLD", "title": "Something else"},
                            {"url": "https://www.youtube.com/shorts/NEW",
                             "title": "The One Habit That Fixed My Mornings 😭"}]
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
    first = clip(db, status="posted", yt_title="Five minute pasta you will make twice 🍝")
    db.log_post(first, "spc_yt", "youtube", "https://www.youtube.com/watch?v=AAAAAAAAAAA", True)
    again = clip(db, yt_title="Five minute pasta you will make twice 🍝")
    poster.publish(db.clip(again), [(p, a) for p, accs in poster.accounts.items() for a in accs])
    sent = [i for post in poster.api.posts for i in post["ids"]]
    assert "spc_yt" not in sent and "spc_tt" in sent                     # everything else still posts
    assert db.all("SELECT error FROM posts WHERE clip_id=? AND platform='youtube'", (again,))[0]["error"] \
        .startswith("skipped: same title")


def test_youtube_upload_skipped_when_the_video_is_already_on_the_channel(poster, db):
    c = clip(db, yt_title="I Tried Waking Up at 5 for a Month 😭")
    poster.api.feeds["spc_yt"] = [{"url": "https://www.youtube.com/shorts/VlmWDNUf10o",
                                   "title": "I Tried Waking Up at 5 for a Month 😭"}]
    poster.publish(db.clip(c), [("youtube", poster.accounts["youtube"][0])])
    assert poster.api.posts == []
    row = db.all("SELECT ok, url FROM posts WHERE clip_id=?", (c,))[0]
    assert row["ok"] == 1 and row["url"].endswith("VlmWDNUf10o")


def test_a_clip_with_a_pending_or_unclear_youtube_post_is_not_uploaded_again(poster, db):
    c = clip(db, status="posted", yt_title="Unique one")
    db.log_post(c, "spc_yt", "youtube", "", False, QUOTA_AFTER_INSERT)
    poster.publish(db.clip(c), [("youtube", poster.accounts["youtube"][0])])
    assert poster.api.posts == []


@pytest.mark.parametrize("platform,takes,tried", [("x", "oauth1", [None, "oauth2", "oauth1"]), ("tiktok", None, [None])])
def test_connect_link_picks_the_way_post_for_me_accepts(monkeypatch, platform, takes, tried):
    from clipper import poster
    asked = []

    class R:
        def __init__(self, ok):
            self.status_code, self.text = (200, "") if ok else (400, "X connection_type is required")

        def json(self):
            return {"url": "https://sign.in/x"}

    def post(url, headers, json, timeout):
        kind = json.get("platform_data", {}).get(platform, {}).get("connection_type")
        asked.append(kind)
        return R(kind == takes)
    monkeypatch.setattr(poster.requests, "post", post)
    assert poster.PostForMe("k").auth_url(platform) == "https://sign.in/x" and asked == tried
