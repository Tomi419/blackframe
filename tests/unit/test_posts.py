"""What each platform gets: which media it takes, the exact text, the labels. Plus settings and keys."""
import os

import pytest

from clipper.config import SettingsError, parse_times
from clipper.posts import account_config, caption_for, problem, split_tags, title_of, x_text

VID = {"file": "/v.mp4", "kind": "video", "duration": 30}
IMG = {"file": "/i.jpg", "kind": "image", "duration": 0}


@pytest.mark.parametrize("media,text,story,ok", [
    ([VID], "hi", False, {"tiktok", "instagram", "youtube", "x"}),
    ([IMG], "hi", False, {"tiktok", "instagram", "x"}),
    ([IMG] * 4, "", False, {"tiktok", "instagram", "x"}),
    ([IMG] * 5, "", False, {"tiktok", "instagram"}),
    ([IMG] * 11, "", False, {"tiktok"}),
    ([IMG, VID], "", False, {"instagram"}),
    ([], "just words", False, {"x"}),
    ([], "  ", False, set()),
    ([dict(VID, duration=200)], "", False, {"tiktok", "instagram", "youtube"}),
    ([dict(VID, duration=200)], "", True, {"tiktok", "youtube"}),
    ([dict(VID, duration=1000)], "", False, {"youtube"}),
])
def test_each_platform_takes_only_what_it_supports(media, text, story, ok):
    assert {p for p in ("tiktok", "instagram", "youtube", "x") if not problem(p, media, text, 140, story)} == ok


def test_hashtags_are_capped_per_platform_and_never_repeated():
    c = {"caption": "Two pans, one dinner #pasta", "hashtags": ["#Pasta", "#easy", "#dinner", "#cook", "#food", "#home"]}
    tags = {p: caption_for(p, c, "#blackframe").count("#") for p in ("tiktok", "instagram", "youtube", "x")}
    assert tags == {"tiktok": 5, "instagram": 5, "youtube": 3, "x": 2}
    assert caption_for("tiktok", c).lower().count("#pasta") == 1
    assert caption_for("x", {"caption": "hi", "hashtags": []}, "blackframe, daily") == "hi\n\n#blackframe #daily"


def test_a_caption_for_one_platform_is_used_as_written():
    c = {"caption": "main", "hashtags": ["#a"], "options": {"captions": {"x": "only on X"}}}
    assert caption_for("x", c, "#b") == "only on X" and caption_for("tiktok", c) == "main\n\n#a"


def test_x_never_goes_over_280():
    assert len(x_text("Z" * 400)) == 280 and x_text("short\n\n#a #b") == "short\n\n#a #b"
    t = caption_for("x", {"caption": "C" * 272, "hashtags": ["#one", "#toolong"]})
    assert len(t) <= 280 and t.endswith("#one")


def test_ai_and_paid_labels_reach_the_platforms_that_have_them():
    c = {"caption": "c", "media": [VID], "options": {"ai": True, "paid": True}}
    base = {"privacy_status": "public"}
    tt, yt, x = (account_config(p, c, base) for p in ("tiktok", "youtube", "x"))
    assert tt["is_ai_generated"] is True and tt["disclose_branded_content"] is True
    assert yt["contains_synthetic_media"] is True and "is_ai_generated" not in yt
    assert all(k["caption"].startswith("#ad ") for k in (tt, yt, x))
    plain = account_config("tiktok", {"caption": "c", "media": [VID]}, base)
    assert "is_ai_generated" not in plain and "disclose_branded_content" not in plain


def test_instagram_placement_follows_the_media():
    def place(media, **o):
        return account_config("instagram", {"caption": "", "media": media, "options": o}, {"share_to_feed": True})
    assert place([VID])["placement"] == "reels" and place([VID])["share_to_feed"] is True
    assert place([IMG])["placement"] == "timeline" and "share_to_feed" not in place([IMG])
    assert place([VID, IMG])["placement"] == "timeline" and place([VID], story=True)["placement"] == "stories"


def test_youtube_title_comes_from_the_caption_when_empty():
    assert title_of({"caption": "Five minute pasta #food\nMore text"}) == "Five minute pasta"
    assert title_of({"yt_title": "A <b> title #shorts", "caption": "x"}) == "A b title"
    assert title_of({"caption": ""}) == "Untitled" and len(title_of({"caption": "x" * 300})) == 95


def test_split_tags():
    assert split_tags("one, #Two two  three!") == ["#one", "#Two", "#three"]


# ── settings ──
def test_posting_times():
    assert parse_times("18:30, 9:05 18:30") == ["09:05", "18:30"]
    for bad in ("25:00", "noon", "", "12.30"):
        with pytest.raises(SettingsError):
            parse_times(bad)


def test_settings_are_validated_saved_and_old_ones_ignored(cfg):
    from clipper.config import ROOT, Config
    cfg.update_settings({"posting.slots": "08:00", "analysis.llm.min_score": "65", "brand.about": "Cooking"})
    cfg.settings_path.write_text(cfg.settings_path.read_text().replace("{", '{"streamers.kai.enabled": true,', 1))
    again = Config(ROOT / "config.yaml", data_dir=cfg.data_dir, load_env=False)
    assert again["posting"]["slots"] == ["08:00"] and again["analysis"]["llm"]["min_score"] == 65
    assert "streamers" not in again.raw
    for bad in ({"posting.mode": "yolo"}, {"analysis.llm.min_score": 500}, {"nope": 1}):
        with pytest.raises(SettingsError):
            cfg.update_settings(bad)


def test_a_new_key_replaces_only_that_line(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("POST_FOR_ME_API_KEY", "old")
    env = tmp_path / ".env"
    env.write_text("# keys\nPOST_FOR_ME_API_KEY=old\nDISCORD_BOT_TOKEN=keep\n")
    cfg.set_key("POST_FOR_ME_API_KEY", " pfm_live_12345678 ", env)
    assert env.read_text() == "# keys\nPOST_FOR_ME_API_KEY=pfm_live_12345678\nDISCORD_BOT_TOKEN=keep\n"
    assert oct(env.stat().st_mode)[-3:] == "600" and os.environ["POST_FOR_ME_API_KEY"] == "pfm_live_12345678"
    for name, v in (("DISCORD_BOT_TOKEN", "abcdefgh123"), ("ANTHROPIC_API_KEY", "a b\nEVIL=1"), ("ANTHROPIC_API_KEY", "")):
        with pytest.raises(SettingsError):
            cfg.set_key(name, v, env)
