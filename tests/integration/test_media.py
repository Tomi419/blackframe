"""Real ffmpeg: the analyser finds the moment, the renderer makes a postable 9:16 clip, the recorder chunks a stream."""
import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

import clipper.analyze as an
from clipper.analyze import SegmentAnalyzer
from clipper.config import Streamer
from clipper.recorder import Recorder
from clipper.render import render_clip


def probe(f):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "stream=codec_type,width,height:format=duration", "-of", "json", str(f)],
                         capture_output=True, text=True, check=True).stdout
    j = json.loads(out)
    v = next(s for s in j["streams"] if s["codec_type"] == "video")
    return v["width"], v["height"], float(j["format"]["duration"]), {s["codec_type"] for s in j["streams"]}


@pytest.fixture
def no_ai(cfg, monkeypatch, fake_words):
    cfg.raw["analysis"]["llm"]["enabled"] = False
    cfg.raw["analysis"]["sound_classifier"] = False
    monkeypatch.setattr(an, "transcribe", lambda audio, t0, a: fake_words(t0 + 30))
    return cfg


def test_analyser_finds_the_loud_moment_with_build_up(no_ai, sample_video):
    picks = SegmentAnalyzer(no_ai).analyze(sample_video, 0.0, [], {"streamer": "Kai Cenat"})
    assert picks, "the 50-53 s burst should be picked"
    p = picks[0]
    assert p["start"] <= 50 <= p["end"]                       # contains the moment
    assert 35 <= 50 - p["start"] <= 52                         # ~40 s build-up (clamped to the segment)
    assert all(p["start"] - 0.05 <= w["s"] and w["e"] <= p["end"] + 0.05 for w in p["words"])


def test_chat_spike_alone_can_pick_a_moment(no_ai, sample_video):
    """Even with flat audio, a chat explosion (KEKW wall) makes a candidate."""
    start = 1_000.0
    chat = [(start + i * 1.0, "u", "hi") for i in range(90)]
    chat += [(start + 76 + i * 0.05, "u", "KEKW 💀 CLIP THAT") for i in range(150)]   # moment ~70 s
    no_ai.raw["analysis"]["candidates_per_segment"] = 3
    an_ = SegmentAnalyzer(no_ai)
    cands = []
    orig = an_._heuristic
    an_._heuristic = lambda c, ctx: cands.extend(c) or orig(c, ctx)
    an_.analyze(sample_video, start, chat, {"streamer": "Kai Cenat"})
    peaks = [c["peak"] for c in cands]
    assert any(abs(p - 70) <= 6 for p in peaks), peaks
    assert max(c["chat_mult"] for c in cands) > 3


def test_render_makes_a_postable_vertical_clip(cfg, sample_video, tmp_path, fake_words):
    out, prev = tmp_path / "c.mp4", tmp_path / "p.mp4"
    render_clip(sample_video, 20, 45, fake_words(30), "KAI MEETS THE COPS 😭", Streamer(name="Kai Cenat"),
                dict(cfg["render"], watermark="@blackframe"), out, prev, tmp_path)
    w, h, dur, kinds = probe(out)
    assert (w, h) == (1080, 1920) and abs(dur - 25) < 0.6 and kinds == {"video", "audio"}
    pw, ph, pdur, _ = probe(prev)
    assert (pw, ph) == (540, 960) and prev.stat().st_size < 9_500_000      # fits Discord's upload limit


@pytest.mark.parametrize("layout,facecam", [("split", [0.7, 0.05, 0.28, 0.3]), ("center", None)])
def test_other_layouts_render(cfg, sample_video, tmp_path, layout, facecam):
    out = tmp_path / f"{layout}.mp4"
    render_clip(sample_video, 5, 20, [], "", Streamer(name="x", layout=layout, facecam=facecam), cfg["render"], out,
                tmp_path / f"{layout}_p.mp4", tmp_path)
    assert probe(out)[:2] == (1080, 1920)


def test_recorder_chunks_a_stream_and_hands_over_each_segment(sample_video, tmp_path):
    got = []
    src = ["ffmpeg", "-v", "error", "-i", str(sample_video), "-c", "copy", "-f", "mpegts", "pipe:1"]
    r = Recorder("file://stream", "twitch", tmp_path / "segs", 20, "best", lambda p, t: got.append((p, t)),
                 source_cmd=src, min_segment_bytes=10_000, min_tail_bytes=10_000)
    r.start()
    deadline = time.time() + 60
    while time.time() < deadline and len(got) < 3:
        time.sleep(0.5)
    r.stop()
    r.join(timeout=20)
    assert len(got) >= 3, got                                  # 90 s / 20 s chunks
    for p, t in got:
        assert p.exists() and p.stat().st_size > 10_000 and t > 0
    assert len({p.name for p, _ in got}) == len(got)            # each segment handed over once
    first_run = sorted(got, key=lambda x: x[0].name)[:3]
    starts = [t for _, t in first_run]
    assert all(b > a for a, b in zip(starts, starts[1:]))         # later chunks start later (stream time)


# ── money: on-screen campaign disclosure + your own videos ──
def make_phone_video(path, seconds=8):
    """An upright phone screen recording (iPhone shape, taller than 9:16)."""
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size=590x1278:rate=30:duration={seconds}",
                    "-f", "lavfi", "-i", f"sine=frequency=300:duration={seconds}", "-shortest", "-c:v", "libx264",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)], check=True)
    return path


def test_disclosure_copy_keeps_length_size_and_sound(cfg, sample_video, tmp_path, fake_words):
    from clipper.render import add_disclosure
    src, prev = tmp_path / "c.mp4", tmp_path / "p.mp4"
    render_clip(sample_video, 10, 22, fake_words(12), "HOOK", Streamer(name="Kai Cenat"), cfg["render"], src, prev,
                tmp_path)
    out = add_disclosure(src, tmp_path / "c_kai.mp4", "Paid partnership", 3, cfg["render"], tmp_path)
    w, h, dur, kinds = probe(out)
    assert (w, h) == (1080, 1920) and abs(dur - probe(src)[2]) < 0.2 and kinds == {"video", "audio"}


def test_own_video_lands_in_review_with_a_caption(cfg, tmp_path, notifier, monkeypatch):
    if "libx264" not in subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout:
        pytest.skip("needs libx264 to make the test video")
    from clipper.db import DB
    from clipper.jobs import make_original
    from clipper.render import layout_for, probe as rprobe
    monkeypatch.setattr(an, "transcribe", lambda audio, t0, a: [{"w": "sealed", "s": 1.0, "e": 1.4},
                                                                {"w": "copy", "s": 1.5, "e": 1.9}])
    src = make_phone_video(tmp_path / "IMG_0001.MOV")
    assert layout_for(rprobe(src)) == "fit"
    db, lines = DB(cfg.data_dir / "clipper.db"), []
    res = make_original(cfg, db, notifier, cfg["analysis"], lines.append, src, "  NEW GTA 6   CONTROVERSY ",
                        "Sealed copies show their code through the case")
    clip = db.clip(res["clip"])
    assert clip["kind"] == "original" and clip["status"] == "pending_review" and clip["hook"] == "NEW GTA 6 CONTROVERSY"
    assert clip["caption"] == "Sealed copies show their code through the case"     # no Claude key: your notes
    assert "#GTA6" in json.loads(clip["hashtags"])
    w, h, dur, kinds = probe(clip["file"])
    assert (w, h) == (1080, 1920) and abs(dur - 8) < 0.5 and kinds == {"video", "audio"}
    assert ("clip_ready", (clip["id"], True)) in notifier.calls
    with pytest.raises(ValueError, match="headline"):
        make_original(cfg, db, notifier, cfg["analysis"], lines.append, src, "   ", "")
