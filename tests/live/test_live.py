"""Live layer: real services and the Mac's own hardware. Run on the Mac:  ./clipperctl selftest --live

Read-only against every service: nothing is posted and no Discord message is sent (the dashboard's
"Test post" is the one deliberate real post).
"""
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import pytest
from dotenv import load_dotenv

from clipper.config import ROOT, Config

load_dotenv(ROOT / ".env", override=True)
mac = pytest.mark.skipif(sys.platform != "darwin", reason="Mac only")


@pytest.fixture(scope="module")
def live_cfg(tmp_path_factory):
    return Config(ROOT / "config.yaml", data_dir=tmp_path_factory.mktemp("live"), load_env=True)


def need(cfg, *names):
    missing = [n for n in names if not cfg.env(n)]
    if missing:
        pytest.fail(f"missing in .env: {', '.join(missing)}")


def test_post_for_me_accounts(live_cfg):
    from clipper.poster import PostForMe
    need(live_cfg, "POST_FOR_ME_API_KEY")
    accs = PostForMe(live_cfg.env("POST_FOR_ME_API_KEY")).accounts()
    for plat in live_cfg["posting"]["platforms"]:
        assert any(a.get("platform") == plat and a.get("status", "connected") == "connected" for a in accs), \
            f"{plat} isn't connected in Post for Me"


def test_post_for_me_feeds_have_view_counts(live_cfg):
    """The Results tab reads views from each account's feed. A 403/404 means: reconnect that account in
    Post for Me with feed access."""
    from clipper.money import item_metrics
    from clipper.poster import PostForMe
    need(live_cfg, "POST_FOR_ME_API_KEY")
    api = PostForMe(live_cfg.env("POST_FOR_ME_API_KEY"))
    problems = []
    for a in api.accounts():
        try:
            items = api.feed(a["id"], limit=5).get("data", [])
        except Exception as e:
            problems.append(f"{a.get('platform')}: {e}")
            continue
        if items and all(item_metrics(i)["views"] is None for i in items):
            problems.append(f"{a.get('platform')}: feed has posts but no view counts ({sorted(items[0])})")
    assert not problems, "; ".join(problems)


def test_discord_bot_reaches_all_channels(live_cfg):
    from clipper.notify import DiscordBot
    need(live_cfg, "DISCORD_BOT_TOKEN")
    bot = DiscordBot(live_cfg.env("DISCORD_BOT_TOKEN"))
    assert bot.me()["id"]
    for key in ("alerts_channel", "clips_channel", "posted_channel"):
        assert bot.req("GET", f"/channels/{live_cfg['discord'][key]}")["id"] == live_cfg["discord"][key]


def test_claude_picks_a_moment(live_cfg, tmp_path):
    from clipper.analyze import judge_with_claude
    need(live_cfg, "ANTHROPIC_API_KEY")
    llm = live_cfg["analysis"]["llm"]
    cand = {"id": 1, "peak": 45, "win_s": 0, "win_e": 67, "audio_z": 6.2, "laugh": 0.9, "excite": 5,
            "words": [{"w": w, "s": 30 + i * 0.5, "e": 30.4 + i * 0.5} for i, w in
                      enumerate("so I put the salt in twice and nobody at the table said a single word until my "
                                "gran stood up and said right who is ordering pizza".split())]}
    out = judge_with_claude(live_cfg.env("ANTHROPIC_API_KEY"), llm["model"],
                            {"brand": "Blackframe", "about": "", "title": "Cooking disasters", "notes": "funny stories",
                             "max_clips": 1, "min_len": 15, "max_len": 65, "pre_roll": 25, "min_score": 60}, [cand], False, tmp_path / "x.ts",
                            llm.get("anthropic_version", "2023-06-01"))
    assert isinstance(out, list)
    for c in out:
        assert {"start", "end", "hook", "caption", "score"} <= set(c)


@mac
def test_speech_to_text_on_apple_gpu(live_cfg):
    from clipper.analyze import load_audio, transcribe
    with tempfile.TemporaryDirectory() as td:
        aiff, wav = Path(td) / "s.aiff", Path(td) / "s.wav"
        subprocess.run(["say", "-o", str(aiff), "this is the one thing nobody tells you about cooking rice"], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(aiff), "-ar", "16000", "-ac", "1", str(wav)], check=True)
        words = transcribe(load_audio(wav), 0.0, live_cfg["analysis"])
    text = " ".join(w["w"].lower() for w in words)
    assert "nobody" in text and "rice" in text and all(w["e"] >= w["s"] for w in words)


@mac
def test_laughter_detector_runs(live_cfg):
    from clipper import sounds
    assert sounds.available()
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "t.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=880:duration=4", str(f)],
                       check=True)
        r, a = sounds.sound_curves(f, 8, 0.5)
    assert len(r) == 8 and np.all((r >= 0) & (r <= 1))


@mac
def test_hardware_encoder_and_caption_font(live_cfg):
    from clipper.render import pick_font, video_encoder_args
    r = live_cfg["render"]
    assert video_encoder_args("auto", r["crf"], r["preset"], "10M")[1] == "h264_videotoolbox"
    assert "Montserrat" in pick_font(r["font"])
