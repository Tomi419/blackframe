"""Stage 4: scoring signals: loudness, chat speed, hype words/emojis, baselines, peak picking."""
import numpy as np

from clipper.analyze import HOP, SR, RobustBaseline, chat_curves, loudness_curve, pick_peaks, smooth


def test_loudness_curve_bins_and_ranks_loud_over_quiet():
    quiet = 0.01 * np.ones(SR * 2, dtype=np.float32)
    loud = 0.5 * np.ones(SR * 2, dtype=np.float32)
    curve = loudness_curve(np.concatenate([quiet, loud]))
    assert len(curve) == int(4 / HOP)
    assert curve[-1] - curve[0] > 30          # ~34 dB louder


def test_loudness_curve_handles_empty_audio():
    assert len(loudness_curve(np.zeros(10, dtype=np.float32))) == 0


def test_smooth_keeps_length():
    x = np.zeros(100)
    x[50] = 10
    y = smooth(x, 3.0)
    assert len(y) == 100 and y.max() < 10 and y[48:53].sum() > 0


def test_chat_is_shifted_back_by_reaction_delay():
    start = 1000.0
    rate, _ = chat_curves([(start + 16.0, "u", "hi")], start, 60, delay=6, keywords=[])
    assert rate.argmax() == int(10 / HOP)      # message at 16 s describes a moment at 10 s


def test_chat_outside_segment_is_ignored():
    rate, kw = chat_curves([(5.0, "u", "KEKW"), (9999.0, "u", "KEKW")], 1000.0, 20, delay=0, keywords=["kekw"])
    assert rate.sum() == 0 and kw.sum() == 0


def test_hype_keywords_emojis_question_spam_and_caps_score():
    start = 0.0
    kws = ["kekw", "w", "💀", "clip that"]
    _, kw = chat_curves([(1, "a", "KEKW"), (2, "b", "w"), (3, "c", "💀💀"), (4, "d", "chat clip that now"),
                         (5, "e", "?????????"), (6, "f", "NO WAY BRO"), (7, "g", "hello there")],
                        start, 20, delay=0, keywords=kws)
    hits = {t: kw[int(t / HOP)] for t in range(1, 8)}
    assert hits[1] >= 1 and hits[2] >= 1 and hits[3] >= 1 and hits[4] >= 1
    assert hits[5] >= 2                       # "?" spam
    assert hits[6] >= 1                       # ALL CAPS
    assert hits[7] == 0                       # ordinary chat


def test_short_keyword_matches_whole_token_only():
    _, kw = chat_curves([(1, "a", "wow nice")], 0.0, 10, delay=0, keywords=["w"])
    assert kw.sum() == 0                      # "w" must not match inside "wow"


def test_robust_baseline_flags_spikes_relative_to_session():
    b = RobustBaseline()
    b.z(np.random.default_rng(0).normal(0, 1, 2000))
    z = b.z(np.array([0.0, 6.0]))
    assert abs(z[0]) < 1 and z[1] > 4


def test_pick_peaks_respects_separation_edges_and_k():
    c = np.zeros(400)
    c[[5, 100, 110, 300]] = [9, 5, 4, 3]       # 5 is inside the edge zone, 110 too close to 100
    peaks = pick_peaks(c, k=3, min_sep_s=45, edge_s=8)
    assert peaks[0] == 100 and 110 not in peaks and 5 not in peaks and 300 in peaks
