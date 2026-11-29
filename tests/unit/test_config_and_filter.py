"""Settings overrides (dashboard) and the GTA 6 game filter."""
import pytest

from clipper.app import is_target_game
from clipper.config import ROOT, Config, SettingsError
from clipper.platforms.base import LiveInfo


def info(title="", category=""):
    return LiveInfo("twitch", "x", "u", title=title, category=category)


@pytest.mark.parametrize("title,category,expected", [
    ("chill stream", "Grand Theft Auto VI", True),
    ("chill stream", "GTA VI", True),
    ("FIRST DAY IN GTA 6 !!!", "", True),
    ("gta6 with the boys", "", True),
    ("GTA VI DAY 1", "", True),
    ("Grand Theft Auto 6 launch", "", True),
    ("GTA RP w/ the boys", "Grand Theft Auto V", False),
    ("GTA V speedrun", "", False),
    ("just chatting", "Just Chatting", False),
    ("GTA 6 THURSDAY!! slots first", "Slots & Casino", False),   # Adin, 17 Nov: title hype, not the game
    ("GTA 6 countdown", "Just Chatting", False),
])
def test_gta6_filter(cfg, title, category, expected):
    assert is_target_game(cfg, info(title, category)) is expected


def test_filter_switch_clips_everything(cfg):
    cfg.update_settings({"game_filter.enabled": False})
    assert is_target_game(cfg, info("just chatting", "Just Chatting"))


def test_settings_validate_and_persist(cfg, tmp_path):
    eff = cfg.update_settings({"posting.mode": "auto", "posting.max_posts_per_day_per_account": "4",
                               "streamers.enabled": {"Adin Ross": False}})
    assert eff["posting.mode"] == "auto" and eff["posting.max_posts_per_day_per_account"] == 4
    assert cfg["posting"]["mode"] == "auto"
    assert {s.name: s.enabled for s in cfg.streamers}["Adin Ross"] is False
    again = Config(ROOT / "config.yaml", data_dir=cfg.data_dir, load_env=False)   # survives a restart
    assert again["posting"]["mode"] == "auto" and not {s.name: s.enabled for s in again.streamers}["Adin Ross"]


@pytest.mark.parametrize("change", [{"posting.mode": "yolo"}, {"posting.max_posts_per_day_per_account": 999},
                                    {"nope": 1}, {"streamers.enabled": {"Nobody": True}},
                                    {"analysis.llm.min_score": "abc"}])
def test_settings_reject_bad_values(cfg, change):
    with pytest.raises(SettingsError):
        cfg.update_settings(change)
    assert cfg["posting"]["mode"] == "review"      # nothing half-applied


def test_config_has_the_three_streamers(cfg):
    names = {s.name: s for s in cfg.streamers}
    assert names["Kai Cenat"].twitch == "kaicenat"
    assert names["Adin Ross"].kick == "adinross"
    assert names["iShowSpeed"].youtube == "@IShowSpeed"


def test_dashboard_changes_reach_the_clip_finder_without_restart(cfg):
    from clipper.analyze import SegmentAnalyzer
    a = SegmentAnalyzer(cfg)
    cfg.update_settings({"analysis.llm.min_score": 80, "analysis.pre_roll_s": 35})
    assert a.a["llm"]["min_score"] == 80 and a.a["pre_roll_s"] == 35


def test_settings_file_changes_apply_without_restart(cfg):
    import json, os, time
    assert cfg["posting"]["max_posts_per_day_per_account"] == 6
    (cfg.data_dir / "settings.json").write_text(json.dumps({"posting.max_posts_per_day_per_account": 10,
                                                            "analysis.llm.min_score": 60}))
    later = time.time() + 5
    os.utime(cfg.data_dir / "settings.json", (later, later))
    assert cfg.reload_if_changed() and not cfg.reload_if_changed()
    assert cfg["posting"]["max_posts_per_day_per_account"] == 10 and cfg["analysis"]["llm"]["min_score"] == 60
