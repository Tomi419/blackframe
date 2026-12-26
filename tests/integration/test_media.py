"""Real ffmpeg: finding the moment in a long video, rendering a postable 9:16 clip, uploads and link imports."""
import http.server
import json
import subprocess
import threading

import pytest

import clipper.analyze as an
from clipper import jobs
from clipper.analyze import SegmentAnalyzer
from clipper.app import App
from clipper.posts import describe_media
from clipper.render import render_clip, upload_copy


class Job:
    id = 1

    def __init__(self):
        self.lines = []

    def say(self, t):
        self.lines.append(t)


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
    monkeypatch.setattr(jobs, "transcribe", lambda audio, t0, a: fake_words(t0 + 1))
    return cfg


def test_analyser_finds_the_loud_moment_with_build_up(no_ai, sample_video):
    picks = SegmentAnalyzer(no_ai).analyze(sample_video, {"brand": "B", "about": "", "title": "t", "notes": ""})
    assert picks, "the 50-53 s burst should be picked"
    p = picks[0]
    assert p["start"] <= 50 <= p["end"] and 20 <= 50 - p["start"] <= 35
    assert all(p["start"] - 0.05 <= w["s"] and w["e"] <= p["end"] + 0.05 for w in p["words"])


@pytest.mark.parametrize("layout", ["fit", "fill"])
def test_render_makes_a_postable_vertical_clip(cfg, sample_video, tmp_path, fake_words, layout):
    out, prev = tmp_path / "c.mp4", tmp_path / "p.mp4"
    render_clip(sample_video, 20, 45, fake_words(30), "THE ONE THING 😭", layout,
                dict(cfg["render"], watermark="@blackframe"), out, prev, tmp_path)
    w, h, dur, kinds = probe(out)
    assert (w, h) == (1080, 1920) and abs(dur - 25) < 0.6 and kinds == {"video", "audio"}
    assert probe(prev)[:2] == (540, 960) and prev.stat().st_size < 9_500_000      # fits Discord's upload limit


def test_a_long_video_becomes_drafts(no_ai, notifier, sample_video):
    app = App(no_ai, notifier=notifier)
    src = no_ai.library / "talk.mp4"
    src.write_bytes(sample_video.read_bytes())
    res = app.job_manager.cut(Job(), str(src), "the best bit", {"ai": True})
    c = app.db.clip(res["clips"][0])
    assert c["status"] == "pending_review" and c["kind"] == "cut" and json.loads(c["options"]) == {"ai": True}
    assert probe(c["file"])[:2] == (1080, 1920) and ("clip_ready", (c["id"], True)) in notifier.calls
    assert src.exists() and not list((no_ai.data_dir / "jobs").rglob("*.mkv"))


def test_a_silent_long_video_says_why(no_ai, notifier, tmp_path):
    f = no_ai.library / "silent.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=size=320x180:rate=10:duration=40",
                    "-pix_fmt", "yuv420p", str(f)], check=True)
    with pytest.raises(ValueError, match="no sound"):
        App(no_ai, notifier=notifier).job_manager.cut(Job(), str(f))


def test_formatting_an_ai_video_without_sound_makes_a_vertical_post(no_ai, notifier):
    """AI video tools often give silent, landscape files."""
    f = no_ai.library / "ai.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=4",
                    "-pix_fmt", "yuv420p", str(f)], check=True)
    app = App(no_ai, notifier=notifier)
    m = describe_media(f)
    res = app.job_manager.format_post(Job(), {"media": [m], "file": str(f), "caption": "c", "hashtags": [],
                                              "platforms": ["tiktok"], "options": {"ai": True}, "status": "approved",
                                              "yt_title": "c", "duration": 4}, "HEADLINE", True, "fill")
    c = app.db.clip(res["clip"])
    assert c["status"] == "approved" and probe(c["file"])[:2] == (1080, 1920) and abs(probe(c["file"])[2] - 4) < 0.3


def _post(f, **k):
    return {"media": [describe_media(f)], "file": str(f), "caption": "c", "hashtags": [], "platforms": ["tiktok"],
            "options": {"ai": True}, "status": "approved", "yt_title": "c", "duration": 6, **k}


def _red(f, t):
    """How many pixels of the follow bar's red a frame shows."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(f), "-frames:v", "1", "-f", "rawvideo",
                          "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    return sum(1 for i in range(0, len(raw) - 2, 3) if raw[i] > 180 and raw[i + 1] < 90 and raw[i + 2] < 90)


def test_the_ending_shows_only_at_the_end_and_keeps_the_shape(no_ai, notifier):
    f = no_ai.library / "wide.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=blue:size=640x360:rate=24:duration=6",
                    "-pix_fmt", "yuv420p", str(f)], check=True)
    app = App(no_ai, notifier=notifier)
    c = app.db.clip(app.job_manager.format_post(Job(), _post(f), "", False, "", ("Who's next?", "Follow for more"))["clip"])
    assert c["file"].endswith("_end.mp4") and probe(c["file"])[:2] == (640, 360) and abs(probe(c["file"])[2] - 6) < 0.2
    assert _red(c["file"], 1) == 0 and _red(c["file"], 5.5) > 500
    c = app.db.clip(app.job_manager.format_post(Job(), _post(f), "", False, "fit", ("Who's next?", "Follow for more"))["clip"])
    assert probe(c["file"])[:2] == (1080, 1920) and _red(c["file"], 1) == 0 and _red(c["file"], 5.5) > 500


def test_a_failed_ending_leaves_the_post_in_drafts(no_ai, notifier, monkeypatch):
    from clipper import jobs
    f = no_ai.library / "x.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=size=64x64:rate=10:duration=1", str(f)], check=True)
    monkeypatch.setattr(jobs, "add_ending", lambda *a: 1 / 0)
    app = App(no_ai, notifier=notifier)
    with pytest.raises(ZeroDivisionError):
        app.job_manager.format_post(Job(), _post(f, scheduled_at=5.0), "", False, "", ("a", "b"))
    c = app.db.all("SELECT * FROM clips")[0]
    assert (c["status"], c["scheduled_at"], c["file"]) == ("pending_review", None, str(f))


def test_a_mov_is_uploaded_as_mp4(sample_video, tmp_path):
    mov = tmp_path / "phone.mov"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-t", "3", "-i", str(sample_video), "-c", "copy", str(mov)], check=True)
    out = upload_copy(mov, tmp_path)
    assert out.suffix == ".mp4" and abs(probe(out)[2] - 3) < 0.3


def test_import_from_a_direct_link(cfg, monkeypatch, tmp_path):
    from PIL import Image
    web = tmp_path / "web"
    web.mkdir()
    Image.new("RGB", (30, 30)).save(web / "a photo.png")
    monkeypatch.undo()                                              # this test talks to its own local server
    h = type("H", (http.server.SimpleHTTPRequestHandler,), {"log_message": lambda *a: None})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), lambda *a: h(*a, directory=str(web)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        url = f"http://127.0.0.1:{srv.server_address[1]}/a%20photo.png?token=1"
        one, two = (jobs.download(url, cfg.library) for _ in range(2))
    finally:
        srv.shutdown()
    assert (one.name, two.name) == ("a_photo.png", "a_photo_2.png") and describe_media(one)["kind"] == "image"
    assert not list(cfg.library.glob("*.part"))
