"""Facecam framing: the streamer's whole face and the gameplay are both in every clip."""
import shutil
import subprocess

import pytest

from clipper.framing import Framing, pick


def steady(cx, cy, size=0.075, n=10):
    return [[(cx, cy, size, 0.9)] for _ in range(n)]


def test_the_face_that_stays_put_is_the_facecam_not_ingame_faces():
    frames = steady(0.885, 0.594)
    for i, fr in enumerate(frames):                  # GTA characters / faces on an in-game phone come and go
        if i % 3 == 0:
            fr += [(0.42 + i * 0.01, 0.25, 0.05, 0.8), (0.53, 0.26 + i * 0.02, 0.05, 0.7)]
    f = pick(frames, 960, 540)
    assert f.kind == "cam" and abs(f.cx - 0.885) < 0.01 and abs(f.cy - 0.594) < 0.01


def test_no_steady_face_means_no_facecam():
    frames = [[(0.1 + i * 0.08, 0.5, 0.06, 0.9)] for i in range(10)]     # a face moving across the screen
    assert pick(frames, 960, 540) is None
    assert pick([[] for _ in range(10)], 960, 540) is None


def test_a_face_filling_the_frame_is_an_irl_camera():
    assert pick(steady(0.5, 0.4, size=0.35), 960, 540).kind == "irl"


@pytest.mark.parametrize("cx,cy,side", [(0.885, 0.594, "right"), (0.127, 0.15, "left"), (0.097, 0.116, "left")])
def test_cam_crop_holds_the_whole_face_and_the_game_window_leaves_the_cam_out(cx, cy, side):
    f = Framing("cam", cx, cy, 0.075, 1920, 1080, 10)
    x, y, w, h = f.cam_box(1080 / 690)
    face_half_w = 0.075 * 1080 / 1920 / 2 * 1.2
    assert x <= cx - face_half_w and x + w >= cx + face_half_w                 # face fully inside, sideways
    assert y <= cy - 0.075 / 2 and y + h >= cy + 0.075 / 2                     # and up and down
    assert 0 <= x and x + w <= 1.0001 and 0 <= y and y + h <= 1.0001           # crop stays in the frame
    zoom, xoff = f.game_window()
    left, right = f.cam_extent()
    shown = (xoff, xoff + 1 / zoom)
    if side == "right":
        assert shown[1] <= left + 1e-6 or zoom == 1.45
    else:
        assert shown[0] >= right - 1e-6 or zoom == 1.45


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_stacked_layout_renders_a_full_9x16_frame(tmp_path):
    from clipper.render import stack_filter
    src = tmp_path / "s.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30",
                    "-t", "1", "-pix_fmt", "yuv420p", str(src)], check=True)
    for cx in (0.885, 0.1, 0.5):
        g, cap_y, hook_y = stack_filter(Framing("cam", cx, 0.5, 0.075, 1920, 1080, 10), 1080, 1920)
        out = tmp_path / f"o{cx}.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-filter_complex", g, "-map", "[v]",
                        "-frames:v", "1", str(out)], check=True)
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0",
                                str(out)], capture_output=True, text=True, check=True).stdout.strip()
        assert probe == "1080,1920" and 0 < cap_y < hook_y < 1920


def test_auto_layout_falls_back_to_the_whole_frame_without_a_facecam(tmp_path, monkeypatch):
    from clipper import framing
    from clipper.config import Streamer
    from clipper.render import choose_layout
    monkeypatch.setattr(framing, "detect", lambda *a, **k: None)
    assert choose_layout(tmp_path / "x.mp4", 0, 10, Streamer(name="A"), 1080, 1920)[3] == "fit"
    monkeypatch.setattr(framing, "detect", lambda *a, **k: Framing("cam", 0.9, 0.6, 0.07, 1920, 1080, 8))
    assert choose_layout(tmp_path / "x.mp4", 0, 10, Streamer(name="A", layout="blur"), 1080, 1920)[3] == "stack"
    monkeypatch.setattr(framing, "detect", lambda *a, **k: Framing("irl", 0.5, 0.4, 0.4, 1920, 1080, 8))
    assert choose_layout(tmp_path / "x.mp4", 0, 10, Streamer(name="A"), 1080, 1920)[3] == "fit"


def test_strong_swearing_is_masked_in_text_but_normal_words_are_left_alone():
    from clipper.render import clean
    assert clean("I DON'T FUCKING KNOW") == "I DON'T F*CKING KNOW"
    assert clean("motherfucker, shit, bitches, dickhead") == "motherf*cker, sh*t, b*tches, d*ckhead"
    assert clean("Dickens assist hell damn cocktail Scunthorpe") == "Dickens assist hell damn cocktail Scunthorpe"


def test_post_captions_and_youtube_titles_are_masked(cfg, notifier):
    from clipper.db import DB
    from clipper.poster import Poster
    db = DB(cfg.data_dir / "clipper.db")
    p = Poster(cfg, db, notifier)
    cid = db.add_clip(streamer="Lacy", file="f", preview="f", hook="H", caption="Lacy said f*ck it and shit hit",
                      hashtags=[], yt_title="Lacy Is Shitting Himself in GTA 6", status="approved", duration=30)
    c = db.clip(cid)
    assert "sh*t hit" in p._account_config("tiktok", "a", c)["configuration"]["caption"]
    assert p._account_config("youtube", "a", c)["configuration"]["title"] == "Lacy Is Sh*tting Himself in GTA 6"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_big_clips_upload_as_a_lighter_copy(tmp_path, monkeypatch):
    from clipper import render
    src = tmp_path / "c.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=30",
                    "-f", "lavfi", "-i", "sine", "-t", "2", "-c:v", "libx264", "-b:v", "20M", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(src)], check=True)
    assert render.upload_copy(src) == src                                  # small: uploaded as it is
    monkeypatch.setattr(render, "UPLOAD_MAX_MB", src.stat().st_size / 2e6)
    up = render.upload_copy(src)
    assert up != src and up.stat().st_size < src.stat().st_size and src.exists()
    assert render.upload_copy(src) == up                                   # made once, then reused
