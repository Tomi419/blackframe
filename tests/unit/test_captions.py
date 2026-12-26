"""The word-by-word caption track."""
from pathlib import Path

from clipper.render import EMOJI, build_caption_track


def caption_entries(lst: Path):
    lines = lst.read_text().splitlines()
    files = [l.split("'")[1] for l in lines if l.startswith("file")]
    durs = [float(l.split()[1]) for l in lines if l.startswith("duration")]
    return files, durs


def test_caption_states_cover_the_whole_clip(cfg, tmp_path, fake_words):
    words = fake_words(1.0)
    lst = build_caption_track(words, 20.0, "THREE THINGS NOBODY TELLS YOU 😭", cfg["render"], 1080, 1920, 1500, 300,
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


def test_written_captions_ask_for_a_follow_and_fit_each_platform(cfg, monkeypatch):
    from clipper import analyze
    seen = []
    monkeypatch.setattr(analyze, "claude_key", lambda c: "k")
    monkeypatch.setattr(analyze, "ask_claude", lambda c, content: seen.append(content[0]["text"]) or {
        "caption": "Hook\nWho fights next? Follow for the next fight", "youtube": "Hook\nSubscribe for the next fight",
        "x": "", "hashtags": ["#a", "b", "c", "d"], "title": "T", "headline": "H"})
    r = analyze.write_caption(cfg, [], "a fight between two knights")
    assert "A reason to follow" in seen[0] and "Never ask for likes" in seen[0] and "{" not in seen[0].split("Reply with")[0]
    assert r["captions"] == {"youtube": "Hook\nSubscribe for the next fight\n\n#a #b #c"}     # nothing for X: it uses the main one
