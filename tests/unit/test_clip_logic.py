"""Stage 5: choosing clips: trim rules, 35-45 s build-up, AI judge contract, heuristic fallback."""
import json
import types

import pytest

import clipper.analyze as an
from clipper.analyze import SegmentAnalyzer, judge_with_claude, words_to_lines


@pytest.fixture
def analyzer(cfg):
    return SegmentAnalyzer(cfg)


def cand(peak, words=()):
    return {"id": 1, "peak": peak, "win_s": max(0, peak - 48), "win_e": peak + 22, "words": list(words),
            "audio_z": 3.0, "chat_mult": 2.0, "laugh": 0.8, "action": 0.1, "excite": 2.5, "chat_sample": []}


def test_clamp_extends_short_clips_to_minimum(analyzer):
    s, e = analyzer._clamp(100, 103, cand(101), 600)
    assert e - s >= analyzer.a["min_clip_seconds"]


def test_clamp_caps_long_clips_keeping_the_payoff(analyzer):
    s, e = analyzer._clamp(10, 200, cand(150), 600)
    assert e == 200 and e - s == analyzer.a["max_clip_seconds"]


def test_clamp_never_cuts_mid_word(analyzer, fake_words):
    words = fake_words(59.0)                   # a word spans 59.0-59.35
    s, e = analyzer._clamp(59.2, 90, cand(80, words), 600)
    assert s <= 59.0


def test_clamp_stays_inside_segment(analyzer):
    s, e = analyzer._clamp(-5, 700, cand(300), 600)
    assert s >= 0 and e <= 600


def test_heuristic_includes_build_up_and_skips_weak_peaks(analyzer):
    strong, weak = cand(200), dict(cand(400), id=2, excite=0.5)
    picks = analyzer._heuristic([strong, weak], {"streamer": "Kai Cenat"})
    assert [p["candidate_id"] for p in picks] == [1]
    assert picks[0]["start"] == 200 - analyzer.a["pre_roll_s"]          # 35-45 s build-up
    assert 35 <= analyzer.a["pre_roll_s"] <= 45


def test_judge_sends_signals_and_build_up_rule_and_parses_fenced_json(monkeypatch, tmp_path):
    sent = {}
    reply = {"clips": [{"candidate_id": 1, "start": 60, "end": 100, "score": 88, "hook": "H", "caption": "c",
                        "hashtags": ["#gta6"], "yt_title": "t", "reason": "r"}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.update(url=url, headers=headers, body=json)
        return types.SimpleNamespace(raise_for_status=lambda: None,
                                     json=lambda: {"content": [{"type": "text",
                                                                "text": "```json\n" + _dumps(reply) + "\n```"}]})
    monkeypatch.setattr(an.requests, "post", fake_post)
    ctx = {"streamer": "Kai Cenat", "game": "GTA 6", "title": "day 1", "max_clips": 2, "min_len": 15,
           "max_len": 65, "pre_roll": 40}
    out = judge_with_claude("k", "claude-opus-5-5", ctx, [cand(100, [{"w": "bro", "s": 90, "e": 90.3}])],
                            False, tmp_path / "x.ts", "2023-06-01")
    assert out == reply["clips"]
    text = " ".join(b["text"] for b in sent["body"]["messages"][0]["content"] if b["type"] == "text")
    assert "BUILD-UP" in text and "40s" in text and "laughter/scream 80%" in text and "bro" in text
    assert sent["headers"]["x-api-key"] == "k" and sent["body"]["model"] == "claude-opus-5-5"


def test_judge_returns_empty_when_reply_has_no_json(monkeypatch, tmp_path):
    monkeypatch.setattr(an.requests, "post", lambda *a, **k: types.SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"content": [{"type": "text", "text": "nothing good"}]}))
    ctx = {"streamer": "x", "game": "g", "title": "t", "max_clips": 1, "min_len": 15, "max_len": 65, "pre_roll": 40}
    assert judge_with_claude("k", "m", ctx, [cand(100)], False, tmp_path / "x.ts") == []


def test_words_to_lines_breaks_on_pauses():
    w = [{"w": "a", "s": 0, "e": 0.2}, {"w": "b", "s": 0.3, "e": 0.5}, {"w": "c", "s": 3, "e": 3.2}]
    assert words_to_lines(w) == ["[0.0-0.5] a b", "[3.0-3.2] c"]


def _dumps(o):
    return json.dumps(o)


def test_claude_is_told_not_to_guess_names():
    from clipper.analyze import JUDGE_PROMPT
    assert "Never guess who someone is" in JUDGE_PROMPT


def test_judge_is_told_the_bar_sends_two_small_frames_and_tracks_tokens(tmp_path, monkeypatch):
    import json as _j
    import subprocess as _sp
    from clipper import analyze as an
    video = tmp_path / "v.mp4"
    _sp.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30", "-t", "20",
             "-pix_fmt", "yuv420p", str(video)], check=True)
    sent = {}

    class R:
        def raise_for_status(self): pass
        def json(self):
            return {"content": [{"type": "text", "text": '{"clips":[],"skipped":[]}'}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 5000, "output_tokens": 120}}
    monkeypatch.setattr(an.requests, "post", lambda *a, **k: (sent.update(k["json"]), R())[1])
    monkeypatch.setattr(an, "USAGE_FILE", tmp_path / "llm_usage.json")
    ctx = {"streamer": "Lacy", "game": "GTA 6", "title": "t", "max_clips": 2, "min_len": 20, "max_len": 90,
           "pre_roll": 40, "min_score": 70}
    an.judge_with_claude("k", "m", ctx, [cand(10), cand(15)], True, video)
    content = sent["messages"][0]["content"]
    assert "score 70 or more" in content[0]["text"]
    assert sum(1 for b in content if b["type"] == "image") == 4               # 2 per candidate, not 3
    an.judge_with_claude("k", "m", ctx, [cand(10)], False, video)
    day = next(iter(_j.loads((tmp_path / "llm_usage.json").read_text()).values()))
    assert day["calls"] == 2 and day["input"] == 10000 and day["output"] == 240


def _two_stage(analyzer, monkeypatch, tmp_path, haiku_scores, sonnet_score=80):
    from clipper import analyze as an
    calls = []

    def fake(key, model, ctx, cands, frames, video, ver="x", _try=1):
        calls.append((model, [c["id"] for c in cands]))
        an.record_usage(model, {"input_tokens": 8000, "output_tokens": 1000})
        if "haiku" in model:
            return [{"candidate_id": i, "score": s, "start": 0, "end": 30} for i, s in haiku_scores.items()]
        return [{"candidate_id": c["id"], "score": sonnet_score, "start": 0, "end": 30, "hook": "H"} for c in cands]
    monkeypatch.setattr(an, "judge_with_claude", fake)
    monkeypatch.setattr(an, "USAGE_FILE", tmp_path / "llm_usage.json")
    analyzer.api_key = "k"
    return calls


def test_haiku_screens_everything_and_sonnet_rechecks_only_what_passed(analyzer, monkeypatch, tmp_path):
    analyzer.cfg.update_settings({"analysis.llm.min_score": 69})
    cands = [dict(cand(100 + i * 50), id=i) for i in range(1, 7)]
    calls = _two_stage(analyzer, monkeypatch, tmp_path, {2: 72, 4: 66, 5: 50})
    picks = analyzer._judge(cands, {"streamer": "Lacy", "game": "GTA 6", "title": "t"}, tmp_path / "v.ts")
    assert calls[0] == ("claude-haiku-5-5", [1, 2, 3, 4, 5, 6])
    assert calls[1] == ("claude-sonnet-5-5", [2, 4])               # 72 and 66 (within the 4-point margin)
    assert [p["candidate_id"] for p in picks] == [2, 4]


def test_no_sonnet_call_when_haiku_finds_nothing(analyzer, monkeypatch, tmp_path):
    cands = [dict(cand(100), id=1)]
    calls = _two_stage(analyzer, monkeypatch, tmp_path, {1: 40})
    assert analyzer._judge(cands, {"streamer": "L", "game": "GTA 6", "title": "t"}, tmp_path / "v.ts") == []
    assert [m for m, _ in calls] == ["claude-haiku-5-5"]


def test_daily_budget_stops_the_recheck_then_all_judging(analyzer, monkeypatch, tmp_path):
    from clipper import analyze as an
    analyzer.cfg.update_settings({"analysis.llm.daily_budget_usd": 0.05})
    cands = [dict(cand(100), id=1)]
    calls = _two_stage(analyzer, monkeypatch, tmp_path, {1: 75}, sonnet_score=77)
    ctx = {"streamer": "L", "game": "GTA 6", "title": "t"}
    analyzer._judge(cands, ctx, tmp_path / "v.ts")              # haiku + sonnet: 0.0013 + 0.026
    analyzer._judge(cands, ctx, tmp_path / "v.ts")              # spent 0.0273 < 0.05: still re-checked
    assert an.spent_today() > 0.05
    calls.clear()
    picks = analyzer._judge(cands, ctx, tmp_path / "v.ts")      # over budget: Haiku's pick kept, no Sonnet
    assert [m for m, _ in calls] == ["claude-haiku-5-5"] and picks[0]["score"] == 75
    warned = []
    analyzer.notify = warned.append
    an.record_usage("claude-sonnet-5-5", {"input_tokens": 10000, "output_tokens": 5000})
    calls.clear()
    assert analyzer._judge(cands, ctx, tmp_path / "v.ts") is None and calls == []    # past 2x: nothing
    analyzer._judge(cands, ctx, tmp_path / "v.ts")
    assert len(warned) == 1


def test_api_failure_skips_the_chunk_instead_of_unjudged_clips(analyzer, monkeypatch, tmp_path):
    from clipper import analyze as an
    def boom(*a, **k):
        raise RuntimeError("credit balance too low")
    monkeypatch.setattr(an, "judge_with_claude", boom)
    analyzer.api_key = "k"
    assert analyzer._judge([dict(cand(100), id=1)], {"streamer": "L", "game": "GTA 6", "title": "t"},
                           tmp_path / "v.ts") == []
