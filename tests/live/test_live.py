"""Live layer: real services and the Mac's own hardware. Run on the Mac:  ./clipperctl selftest --live

Read-only against every service: nothing is posted and no Discord message is sent (the dashboard's
"Send test post" is the one deliberate real post).
"""
import shutil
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


def test_twitch_api(live_cfg):
    from clipper.platforms.twitch import Twitch
    need(live_cfg, "TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET")
    assert isinstance(Twitch(live_cfg.env("TWITCH_CLIENT_ID"), live_cfg.env("TWITCH_CLIENT_SECRET"))
                      .check_many(["kaicenat"]), dict)


def test_kick_api_and_chatroom(live_cfg):
    from clipper.platforms.kick import Kick
    need(live_cfg, "KICK_CLIENT_ID", "KICK_CLIENT_SECRET")
    k = Kick(live_cfg.env("KICK_CLIENT_ID"), live_cfg.env("KICK_CLIENT_SECRET"))
    k.check("adinross")                                         # raises on auth problems
    assert k.chatroom_id("adinross", 875062)


def test_youtube_api(live_cfg):
    from clipper.platforms.youtube import YouTube
    need(live_cfg, "YOUTUBE_API_KEY")
    assert YouTube(live_cfg.env("YOUTUBE_API_KEY")).channel_id("@IShowSpeed").startswith("UC")


@pytest.mark.parametrize("url", ["https://www.twitch.tv/kaicenat", "https://kick.com/adinross",
                                 "https://www.youtube.com/@IShowSpeed/live"])
def test_streamlink_can_record_each_platform(url):
    exe = shutil.which("streamlink") or str(Path(sys.executable).parent / "streamlink")
    assert subprocess.run([exe, "--can-handle-url", url]).returncode == 0, f"streamlink has no plugin for {url}"


def test_post_for_me_accounts(live_cfg):
    from clipper.poster import PostForMe
    need(live_cfg, "POST_FOR_ME_API_KEY")
    accs = PostForMe(live_cfg.env("POST_FOR_ME_API_KEY")).accounts()
    for plat in live_cfg["posting"]["platforms"]:
        assert any(  # connect each platform in the Post for Me dashboard
a.get("platform") == plat and a.get("status", "connected") == "connected" for a in accs), plat


def test_post_for_me_feeds_have_view_counts(live_cfg):
    """The Money tab reads views from each account's feed. A 403/404 means: reconnect that account in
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
    for key in ("live_alerts_channel", "clips_channel", "posted_channel"):
        assert bot.req("GET", f"/channels/{live_cfg['discord'][key]}")["id"] == live_cfg["discord"][key]


def test_claude_judge_real_call(live_cfg, tmp_path):
    from clipper.analyze import judge_with_claude
    need(live_cfg, "ANTHROPIC_API_KEY")
    llm = live_cfg["analysis"]["llm"]
    cand = {"id": 1, "peak": 45, "win_s": 0, "win_e": 67, "audio_z": 6.2, "chat_mult": 9.5, "laugh": 0.9,
            "action": 0.7, "excite": 5,
            "chat_sample": ["KEKW", "NO WAY 💀", "CLIP THAT", "the cops really flipped him", "W"],
            "words": [{"w": w, "s": 30 + i * 0.5, "e": 30.4 + i * 0.5} for i, w in
                      enumerate("chat watch this I'm gonna jump the bridge NO NO NO the cops just flipped my car "
                                "bro I can't even be mad".split())]}
    out = judge_with_claude(live_cfg.env("ANTHROPIC_API_KEY"), llm["model"],
                            {"streamer": "Kai Cenat", "game": "GTA 6", "title": "GTA 6 DAY 1", "max_clips": 1,
                             "min_len": 15, "max_len": 65, "pre_roll": 40}, [cand], False, tmp_path / "x.ts",
                            llm.get("anthropic_version", "2023-06-01"))
    assert isinstance(out, list)
    for c in out:
        assert {"start", "end", "hook", "caption", "score"} <= set(c)


@mac
def test_speech_to_text_on_apple_gpu(live_cfg):
    from clipper.analyze import load_audio, transcribe
    with tempfile.TemporaryDirectory() as td:
        aiff, wav = Path(td) / "s.aiff", Path(td) / "s.wav"
        subprocess.run(["say", "-o", str(aiff), "chat clip that right now, the cops just flipped my car"], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(aiff), "-ar", "16000", "-ac", "1", str(wav)], check=True)
        words = transcribe(load_audio(wav), 0.0, live_cfg["analysis"])
    text = " ".join(w["w"].lower() for w in words)
    assert "clip" in text and "cops" in text and all(w["e"] >= w["s"] for w in words)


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


def test_kick_chat_connects():
    """Adin's chat must actually connect (Kick rotated its chat key in Oct 2026)."""
    import asyncio
    import json as _j

    import websockets

    from clipper.platforms.kick import PUSHER_URL, resolve_pusher
    key, cluster = resolve_pusher()

    async def go():
        async with websockets.connect(PUSHER_URL.format(key=key, cluster=cluster), origin="https://kick.com") as ws:
            await ws.send(_j.dumps({"event": "pusher:subscribe",
                                    "data": {"auth": "", "channel": "chatrooms.875062.v2"}}))
            for _ in range(5):
                m = _j.loads(await asyncio.wait_for(ws.recv(), 15))
                assert m.get("event") != "pusher:error", m
                if m.get("event") == "pusher_internal:subscription_succeeded":
                    return True
    assert asyncio.run(go()), f"no subscription with app {key} ({cluster})"
