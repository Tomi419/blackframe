"""Building an AI video for real with ffmpeg: mixed clips and stills in, one vertical labelled draft out."""
import json
import subprocess

import pytest
from PIL import Image

from clipper import studio as st_mod
from clipper.app import App
from clipper.gui import Api
from clipper.render import probe


class Job:
    id = 7

    def say(self, t):
        pass


@pytest.fixture
def app(cfg, notifier, monkeypatch):
    cfg.raw["render"].update(width=270, height=480)
    a, lib = App(cfg, notifier=notifier), cfg.library

    def ff(*args):
        subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)
    ff("-f", "lavfi", "-i", "testsrc2=size=360x640:rate=24:duration=2", "-pix_fmt", "yuv420p", str(lib / "silent.mp4"))
    ff("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=2", "-f", "lavfi", "-i", "sine=duration=2",
       "-pix_fmt", "yuv420p", "-c:a", "aac", str(lib / "wide.mp4"))
    Image.new("RGB", (300, 300), "orange").save(lib / "still.png")

    def fake_speak(text, voice, out):
        ff("-f", "lavfi", "-i", "sine=frequency=300:duration=2.6", "-ar", "48000", "-ac", "2", str(out))
    monkeypatch.setattr(st_mod, "speak", fake_speak)
    monkeypatch.setattr(st_mod, "voices", lambda: ["Ava"])
    return a


def test_mixed_scenes_become_one_labelled_draft(app):
    api = Api(app)
    p = api.studio_do("clips", {"media": ["library/silent.mp4", "library/still.png", "library/wide.mp4"]})
    s = p["scenes"]
    assert [x["kind"] for x in s] == ["video", "image", "video"] and not any(x["missing"] for x in s)
    s[0]["say"], s[1]["seconds"] = "This line is longer than its clip.", 2
    api.studio_do("save", {"id": p["id"], "headline": "Hello", "caption": "Look", "scenes": s})
    cid = app.studio.build(Job(), p["id"])["clip"]
    d = api.view(app.db.clip(cid))
    info = probe(app.cfg.data_dir / "clips" / d["media"][0]["ref"].split("/")[1])
    assert (info["width"], info["height"]) == (270, 480) and info["duration"] == pytest.approx(2.9 + 2 + 2, abs=0.25)
    assert d["options"]["ai"] is True and d["status"] == "pending_review" and d["caption"] == "Look"
    assert not list((app.cfg.data_dir / "work").glob("studio-*"))

    # built again: same draft, new video, and the words edited in Drafts stay
    app.db.set_clip(cid, caption="Edited by hand")
    first = app.db.clip(cid)["file"]
    again = Job()
    again.id = 8
    assert app.studio.build(again, p["id"])["clip"] == cid
    c = app.db.clip(cid)
    assert c["caption"] == "Edited by hand" and c["file"] != first and json.loads(c["media"])[0]["file"] == c["file"]

    # already queued: a new draft, the queued post is left alone
    app.db.set_clip(cid, status="approved")
    third = Job()
    third.id = 9
    assert app.studio.build(third, p["id"])["clip"] != cid


def test_build_needs_every_scene(app):
    p = app.studio.from_clips([app.cfg.library / "still.png"])
    app.studio.save({"id": p["id"], "scenes": [*p["scenes"], {"say": "x"}]})
    with pytest.raises(ValueError, match="scene 2 has no clip"):
        app.studio.build(Job(), p["id"])


def test_making_needs_approved_credits(app):
    p = app.studio.from_clips([app.cfg.library / "still.png"])
    with pytest.raises(ValueError, match="approved"):
        Api(app).start_job({"kind": "make", "id": p["id"]})
    with pytest.raises(KeyError):
        Api(app).start_job({"kind": "build", "id": "../../x"})
