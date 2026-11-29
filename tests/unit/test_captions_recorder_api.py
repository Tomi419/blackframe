"""Caption timeline (render), recorder command building, dashboard API rules."""
import json
from pathlib import Path

import pytest

from clipper.db import DB
from clipper.gui import Api
from clipper.recorder import Recorder, seg_wall_start
from clipper.render import EMOJI, build_caption_track


# ── captions ──
def caption_entries(lst: Path):
    lines = lst.read_text().splitlines()
    files = [l.split("'")[1] for l in lines if l.startswith("file")]
    durs = [float(l.split()[1]) for l in lines if l.startswith("duration")]
    return files, durs


def test_caption_states_cover_the_whole_clip(cfg, tmp_path, fake_words):
    words = fake_words(1.0)
    lst = build_caption_track(words, 20.0, "KAI MEETS THE COPS 😭", cfg["render"], 1080, 1920, 1500, 300,
                              tmp_path, "c")
    files, durs = caption_entries(lst)
    assert abs(sum(durs) - 20.0) < 0.05
    assert len(files) == len(durs) + 1                 # concat demuxer needs the last file twice
    assert len(set(files)) >= len(words)              # one highlighted state per word (+ hook/blank)


def test_no_speech_still_gives_a_valid_track(cfg, tmp_path):
    files, durs = caption_entries(build_caption_track([], 12.0, "", cfg["render"], 1080, 1920, 1500, 300,
                                                      tmp_path, "c"))
    assert abs(sum(durs) - 12.0) < 0.05


def test_emoji_are_stripped_from_burned_in_text():
    assert EMOJI.sub("", "COPS 😭💀 GOT HIM").split() == ["COPS", "GOT", "HIM"]


# ── recorder ──
def rec(tmp_path, platform="twitch", **kw):
    return Recorder("https://www.twitch.tv/kaicenat", platform, tmp_path, 600, "720p60,best", lambda *a: None, **kw)


def test_streamlink_command_for_twitch(tmp_path):
    cmd = rec(tmp_path, twitch_oauth="abc")._source_cmd(False)
    assert cmd[0] == "streamlink" or cmd[0] == "yt-dlp"
    if cmd[0] == "streamlink":
        assert "--twitch-disable-ads" in cmd and any("OAuth abc" in c for c in cmd) and cmd[-1] == "720p60,best"


def test_ytdlp_fallback_and_test_override(tmp_path):
    assert rec(tmp_path)._source_cmd(True)[0] == "yt-dlp"
    assert rec(tmp_path, source_cmd=["ffmpeg", "-i", "x"])._source_cmd(False) == ["ffmpeg", "-i", "x"]


def test_segment_name_gives_wall_clock_start():
    import datetime
    t0 = seg_wall_start(Path("seg_20261119-201500_0000.ts"))
    t3 = seg_wall_start(Path("seg_20261119-201500_0003.ts"), 600)
    assert datetime.datetime.fromtimestamp(t0).strftime("%H:%M") == "20:15" and t3 - t0 == 1800


# ── dashboard API rules ──
class _App:
    def __init__(self, cfg, notifier):
        self.cfg, self.n, self.db, self.poster = cfg, notifier, DB(cfg.data_dir / "clipper.db"), None


@pytest.fixture
def api(cfg, notifier):
    return Api(_App(cfg, notifier))


def test_approve_and_reject_transitions(api):
    db = api.app.db
    a = db.add_clip(streamer="K", status="pending_review", hook="h", discord_msg_id="m")
    b = db.add_clip(streamer="K", status="pending_review", hook="h")
    assert api.decide(a, "approve")["status"] == "approved"
    assert api.decide(b, "reject")["status"] == "rejected"
    with pytest.raises(ValueError):
        api.decide(a, "approve")                     # already approved
    with pytest.raises(KeyError):
        api.decide(999, "approve")


def test_test_clips_never_enter_the_public_queue(api):
    t = api.app.db.add_clip(streamer="TEST", status="test_pending", hook="h")
    assert api.decide(t, "approve")["status"] == "test_approved"


def test_edit_normalises_hashtags_and_limits_lengths(api):
    db = api.app.db
    c = db.add_clip(streamer="K", status="pending_review", hook="h")
    out = api.edit(c, {"hashtags": "gta6, #kaicenat  fyp", "yt_title": "x" * 300, "status": "posted"})
    assert json.loads(out["hashtags"]) == ["#gta6", "#kaicenat", "#fyp"]
    assert len(out["yt_title"]) == 100 and out["status"] == "pending_review"   # status not editable


def test_unknown_job_is_rejected(api):
    with pytest.raises(ValueError):
        api.start_job({"kind": "rm -rf"})
