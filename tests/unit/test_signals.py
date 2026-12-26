"""Scoring signals: loudness, baselines, peak picking."""
import numpy as np

from clipper.analyze import HOP, SR, RobustBaseline, loudness_curve, pick_peaks, smooth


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
