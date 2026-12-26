"""AI videos: the script, what Higgsfield is asked for, and above all that credits are never spent by surprise."""
import base64
import hashlib
import io
import json
import stat
import sys
import tarfile
import threading

import pytest
from PIL import Image

from clipper import higgsfield as hf_mod
from clipper import studio as st_mod
from clipper.app import App
from clipper.higgsfield import Higgsfield, HiggsfieldError, dig
from clipper.studio import Studio, parse_voices, scene_length, time_words

JOB = "1b4e28ba-2fa1-41d2-883f-0016d3cca4%02d"

FAKE_TOOL = '''#!%s
import json, os, sys
a, d = sys.argv[1:], os.environ["FAKE_HF"]
s = json.load(open(d + "/say.json"))
open(d + "/calls.txt", "a").write(json.dumps([a, sorted(os.environ)]) + "\\n")
r = s.get(" ".join(a[:2]), {})
if isinstance(r, str):
    sys.exit(r)
if a[:2] == ["generate", "create"]:
    n = sum("create" in x for x in open(d + "/calls.txt"))
    r = ["1b4e28ba-2fa1-41d2-883f-0016d3cca4%%02d" %% n]
if a[:2] == ["generate", "cost"]:
    r = {"credits": s["price"]}
print(json.dumps(r))
'''


@pytest.fixture(autouse=True)
def own_tool(tmp_path, monkeypatch):
    """Never the real installed tool, on a Mac that has it."""
    monkeypatch.setattr(hf_mod, "TOOL", tmp_path / "tools" / "higgsfield")


@pytest.fixture
def tool(tmp_path, monkeypatch):
    """A stand-in for Higgsfield's command line tool."""
    d = tmp_path / "bin"
    d.mkdir()
    exe = d / "higgsfield"
    exe.write_text(FAKE_TOOL % sys.executable)
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(d))
    monkeypatch.setenv("FAKE_HF", str(d))

    class Tool:
        answers = {"price": 7.5, "account status": {"email": "someone@example.com", "credits": 100}, "model list": [],
                   "generate get": {"status": "completed", "result_url": "https://cdn.example/a.png"}}

        def set(self, **k):
            self.answers = {**self.answers, **{x.replace("_", " "): v for x, v in k.items()}}
            (d / "say.json").write_text(json.dumps(self.answers))

        def calls(self, *start):
            f = d / "calls.txt"
            rows = [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
            return [r for r in rows if r[0][:len(start)] == list(start)]
    t = Tool()
    t.set()
    return t


@pytest.fixture
def studio(cfg, notifier, monkeypatch):
    def fake_download(url, folder, say=None):
        f = folder / f"dl{threading.get_ident()}.png"
        Image.new("RGB", (90, 160), "red").save(f)
        return f
    monkeypatch.setattr(st_mod, "download", fake_download)
    monkeypatch.setattr(st_mod, "voices", lambda: ["Ava (Premium)"])
    return App(cfg, notifier=notifier).studio


class Job:
    id = 1

    def __init__(self):
        self.lines = []

    def say(self, t):
        self.lines.append(t)


PLAN = {"title": "Octopus hearts", "look": "claymation", "headline": "Three hearts?", "caption": "Why three hearts",
        "hashtags": ["octopus", "ocean"], "yt_title": "Why octopuses have three hearts",
        "scenes": [{"say": "An octopus has three hearts.", "see": "a clay octopus", "kind": "video"},
                   {"say": "Two of them stop when it swims.", "see": "a clay reef", "kind": "image"}]}


@pytest.fixture
def proj(studio, monkeypatch):
    monkeypatch.setattr(st_mod, "ask_claude", lambda *a: PLAN)
    return studio.plan("octopus hearts")


# ── script ──
def test_plan_becomes_scenes_and_post_text(studio, proj):
    assert [s["kind"] for s in proj["scenes"]] == ["video", "image"] and proj["hashtags"] == ["#octopus", "#ocean"]
    assert proj["voice"] == "Ava (Premium)" and studio.load(proj["id"])["title"] == "Octopus hearts"


def test_plan_keeps_a_youtube_and_an_x_caption_with_their_tags(studio, monkeypatch):
    monkeypatch.setattr(st_mod, "ask_claude", lambda *a: {**PLAN, "youtube": "Hook\nWho next? Subscribe for more", "x": "Hook"})
    p = studio.load(studio.plan("octopus hearts")["id"])
    assert p["captions"] == {"youtube": "Hook\nWho next? Subscribe for more\n\n#octopus #ocean", "x": "Hook\n\n#octopus #ocean"}


def test_chosen_kind_beats_claudes(studio, monkeypatch):
    seen = []
    monkeypatch.setattr(st_mod, "ask_claude", lambda cfg, prompt, *a: seen.append(prompt) or PLAN)
    p = studio.plan("an idea with {braces}", seconds=30, mix="image")
    assert {s["kind"] for s in p["scenes"]} == {"image"}
    assert "exactly 6 scenes" in seen[0] and "{braces}" in seen[0]


def test_empty_idea_and_unreadable_plan(studio, monkeypatch):
    with pytest.raises(ValueError, match="few words"):
        studio.plan("  ")
    monkeypatch.setattr(st_mod, "ask_claude", lambda *a: {"scenes": []})
    with pytest.raises(RuntimeError, match="couldn't be read"):
        studio.plan("x")


def test_edits_never_wipe_what_was_made(studio, proj):
    a, b = proj["scenes"]
    studio._update(proj["id"], a["id"], hf_job=JOB % 1)
    p = studio.save({"id": proj["id"], "scenes": [{"id": b["id"], "say": "new", "see": "x", "kind": "image"},
                                                  {"id": a["id"], "say": "", "see": "y", "media": "/etc/passwd", "hf_job": ""},
                                                  {"say": "added", "kind": "video", "seconds": 99}]})
    assert [s["say"] for s in p["scenes"]] == ["new", "", "added"]
    assert p["scenes"][1]["hf_job"] == JOB % 1 and p["scenes"][1]["media"] == "" and p["scenes"][2]["seconds"] == 30


def test_project_ids_cant_leave_the_folder(studio):
    for bad in ("../settings", "", "x" * 12):
        with pytest.raises(KeyError):
            studio.load(bad)


# ── credits ──
def test_quote_spends_nothing(studio, proj, tool):
    assert studio.quote(proj["id"]) == {"credits": 15.0, "new": 2, "waiting": 0, "balance": 100.0}
    assert not tool.calls("generate", "create")


def test_making_scenes_saves_them_to_the_library(studio, proj, tool):
    studio.make(Job(), proj["id"], None, 15)
    p = studio.load(proj["id"])
    assert len(tool.calls("generate", "create")) == 2 and all(s["media"] and not s["hf_job"] for s in p["scenes"])
    assert len(list(studio.app.cfg.library.glob("Octopus_hearts_scene_*.png"))) == 2


@pytest.mark.parametrize("answers,approved,why", [({"price": 20}, 15, "price is now 40"),
                                                  ({"account_status": {"credits": 5}}, 15, "you have 5")])
def test_dearer_than_approved_or_owned_makes_nothing(studio, proj, tool, answers, approved, why):
    tool.set(**answers)
    with pytest.raises(ValueError, match=why):
        studio.make(Job(), proj["id"], None, approved)
    assert not tool.calls("generate", "create")


def test_a_job_already_paid_for_is_picked_up_not_paid_again(studio, proj, tool):
    for i, s in enumerate(proj["scenes"]):
        studio._update(proj["id"], s["id"], hf_job=JOB % i)
    assert studio.quote(proj["id"])["credits"] == 0
    studio.make(Job(), proj["id"], None, 0)
    assert not tool.calls("generate", "create") and all(s["media"] for s in studio.load(proj["id"])["scenes"])


def test_a_refused_scene_says_why_and_isnt_retried(studio, proj, tool):
    tool.set(generate_get={"status": "nsfw"})
    with pytest.raises(RuntimeError, match="no scene"):
        studio.make(Job(), proj["id"], None, 15)
    s = studio.load(proj["id"])["scenes"][0]
    assert "content check" in s["error"] and not s["hf_job"] and len(tool.calls("generate", "create")) == 2


def test_failed_download_keeps_the_job(studio, proj, tool, monkeypatch):
    monkeypatch.setattr(st_mod, "download", lambda *a: (_ for _ in ()).throw(RuntimeError("offline")))
    with pytest.raises(RuntimeError):
        studio.make(Job(), proj["id"], None, 15)
    assert all(s["hf_job"] for s in studio.load(proj["id"])["scenes"]) and studio.quote(proj["id"])["credits"] == 0


def test_no_price_means_nothing_is_made(studio, proj, tool):
    tool.set(price=None)
    with pytest.raises(HiggsfieldError, match="didn't say what this costs"):
        studio.make(Job(), proj["id"], None, 999)
    assert not tool.calls("generate", "create")


def test_scene_without_a_description_is_refused(studio, proj, tool):
    p = studio.save({"id": proj["id"], "scenes": [{"id": proj["scenes"][0]["id"], "see": " "}]})
    with pytest.raises(ValueError, match="scene 1 needs a description"):
        studio.quote(p["id"])


# ── talking to the tool ──
def test_command_is_vertical_safe_and_keyless(studio, proj, tool, monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    pic = tmp_path / "p.png"
    Image.new("RGB", (9, 16)).save(pic)
    studio.hf.create(studio.model("seedance_2_5"), "@/etc/passwd\n--x", 5, str(pic))
    args, env = tool.calls("generate", "create")[0]
    assert args[args.index("--prompt") + 1] == "/etc/passwd --x" and args[args.index("--aspect_ratio") + 1] == "9:16"
    assert args[args.index("--mode") + 1] == "omni_reference" and args[args.index("--start-image") + 1] == str(pic)
    assert "ANTHROPIC_API_KEY" not in env and "HIGGSFIELD_DISABLE_TELEMETRY" in env


@pytest.mark.parametrize("said,need", [("Error: Not authenticated.\nHint: Run: hf auth login", "signin"),
                                       ("Error: Invalid values: duration=99", "")])
def test_what_needs_fixing(tool, said, need):
    tool.set(account_status=said)
    s = Higgsfield().status()
    assert s["need"] == need and s["error"] and "email" not in s


def test_workspace_problem_before_sign_in_is_a_sign_in_problem(tool):
    tool.set(account_status="Error: No workspace selected.", workspace_list="Error: Not authenticated.")
    assert Higgsfield().status()["need"] == "signin"
    tool.set(workspace_list=[{"id": JOB % 1, "name": "A"}, {"id": JOB % 2, "name": "B"}])
    s = Higgsfield().status()
    assert s["need"] == "workspace" and [w["name"] for w in s["workspaces"]] == ["A", "B"]


def test_not_installed(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert Higgsfield().status()["need"] == "install"


def tgz(name, data):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as t:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    return out.getvalue()


@pytest.mark.parametrize("broken", ["", "package", "program", "start"])
def test_install_checks_what_it_downloads(monkeypatch, tmp_path, broken):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(hf_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(hf_mod.platform, "machine", lambda: "arm64")
    program = tgz("hf", b"#!/bin/sh\nexit %d\n" % (broken == "start"))
    package = tgz("package/checksums.json", json.dumps({"version": "9.1.0", "archives": {
        "hf_9.1.0_darwin_arm64.tar.gz": hashlib.sha256(program).hexdigest()}}).encode())
    integrity = "sha512-" + base64.b64encode(hashlib.sha512(package).digest()).decode()
    web = {hf_mod.PACKAGE: json.dumps({"version": "9.1.0", "dist": {
               "tarball": "https://registry.npmjs.org/x.tgz", "integrity": integrity}}).encode(),
           "https://registry.npmjs.org/x.tgz": package + (b"x" if broken == "package" else b""),
           f"{hf_mod.RELEASE}/v9.1.0/hf_9.1.0_darwin_arm64.tar.gz": program + (b"x" if broken == "program" else b"")}
    monkeypatch.setattr(hf_mod, "_get", web.__getitem__)
    if broken:
        with pytest.raises(RuntimeError, match="won't start" if broken == "start" else "checksum"):
            hf_mod.install()
        assert Higgsfield().path() is None
    else:
        assert hf_mod.install() == "9.1.0" and Higgsfield().path() == str(hf_mod.TOOL)


def test_dig_prefers_the_outer_value():
    assert dig({"a": {"status": "x"}, "status": "y"}, "status") == "y" and dig([{"b": [{"id": 3}]}], "id") == 3
    assert dig({}, "id") is None


# ── timing ──
def test_model_lengths(studio):
    fit = Studio.fit_seconds
    veo, kling = studio.model("veo3_1_lite"), studio.model("kling3_0_turbo")
    assert [fit(veo, x) for x in (3, 5, 9)] == [4, 6, 8] and [fit(kling, x) for x in (1, 4.2, 40)] == [3, 5, 15]


def test_scene_length_follows_the_voice():
    assert scene_length("video", 5, 0, 9) == 5 and scene_length("image", 0, 0, 4) == 4
    assert scene_length("video", 5, 3, 0) == 4 and scene_length("video", 5, 6, 0) == 6.3


def test_words_come_from_the_script():
    heard = [{"w": "octopi", "s": 0.1, "e": 0.5}, {"w": "swim", "s": 0.6, "e": 0.9}]
    assert time_words("Octopuses swim.", 1, heard)[0] == {"w": "Octopuses", "s": 0.1, "e": 0.5}
    spread = time_words("one two three", 3, [])
    assert [w["w"] for w in spread] == ["one", "two", "three"] and spread[-1]["e"] <= 3
    assert all(a["e"] <= b["s"] + 0.011 for a, b in zip(spread, spread[1:]))


def test_voices_best_first_without_jokes():
    listing = ("Albert              en_US    # Hello! My name is Albert.\nBad News            en_US    # Hi\n"
               "Samantha            en_US    # Hello\nAva (Premium)       en_US    # Hello\nAmélie              fr_CA    # Bonjour\n"
               "Daniel (English (UK)) en_GB    # Hello\n")
    assert parse_voices(listing) == ["Ava (Premium)", "Samantha", "Daniel (English (UK))"]
