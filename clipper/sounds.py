"""Laughter / screaming / cheering / gunfire detection using Apple's built-in sound classifier.

macOS ships a ~300-class sound classifier (SoundAnalysis framework, runs on the Neural Engine).
We run it over each 10-minute chunk and turn it into two curves (0..1 per 0.5 s bin):
  reaction: laughter, giggling, screaming, shouting, cheering, gasps
  action:   gunfire, explosions, sirens, crashes (GTA chaos)
On non-Macs, or if pyobjc isn't installed, both curves are zeros and nothing else changes.
"""
from __future__ import annotations

import logging
import platform
import re
import subprocess
import tempfile
from pathlib import Path

import numpy as np

log = logging.getLogger("sounds")

REACTION = re.compile(r"laugh|giggl|chuckl|snicker|scream|shout|yell|cheer|gasp|whoop|crowd")
ACTION = re.compile(r"gunshot|gunfire|explosion|boom|siren|crash|skid|car_alarm|machine_gun")

_available: bool | None = None


def available() -> bool:
    global _available
    if _available is None:
        _available = False
        if platform.system() == "Darwin":
            try:
                import SoundAnalysis  # noqa: F401
                from CoreMedia import CMTimeGetSeconds  # noqa: F401
                _available = True
            except Exception as e:
                log.info("Apple sound classifier unavailable (%s): laughter signal off", e)
    return _available


_Observer = None


def _observer_class():
    """ObjC classes can only be registered once per process, so build it lazily a single time."""
    global _Observer
    if _Observer is not None:
        return _Observer
    import objc
    import SoundAnalysis  # noqa: F401  (loads the SNResultsObserving protocol)
    from CoreMedia import CMTimeGetSeconds
    from Foundation import NSObject

    proto = objc.protocolNamed("SNResultsObserving")

    class ClipperSoundObserver(NSObject, protocols=[proto]):
        def request_didProduceResult_(self, request, result):
            tr = result.timeRange()
            start, dur = CMTimeGetSeconds(tr.start), CMTimeGetSeconds(tr.duration)
            scores = {str(c.identifier()): float(c.confidence()) for c in result.classifications()}
            self.rows.append((start, dur, scores))

        def request_didFailWithError_(self, request, error):
            log.warning("sound classifier error: %s", error)

        def requestDidComplete_(self, request):
            pass

    _Observer = ClipperSoundObserver
    return _Observer


def _classify(wav: Path) -> list[tuple[float, float, dict]]:
    import SoundAnalysis as SA
    from Foundation import NSURL

    obs = _observer_class().alloc().init()
    obs.rows = []
    url = NSURL.fileURLWithPath_(str(wav))
    analyzer, err = SA.SNAudioFileAnalyzer.alloc().initWithURL_error_(url, None)
    if analyzer is None:
        raise RuntimeError(f"analyzer init failed: {err}")
    req, err = SA.SNClassifySoundRequest.alloc().initWithClassifierIdentifier_error_(
        SA.SNClassifierIdentifierVersion1, None)
    if req is None:
        raise RuntimeError(f"request init failed: {err}")
    req.setOverlapFactor_(0.5)
    ok, err = analyzer.addRequest_withObserver_error_(req, obs, None)
    if not ok:
        raise RuntimeError(f"addRequest failed: {err}")
    analyzer.analyze()  # synchronous
    return obs.rows


def sound_curves(video: Path, n_bins: int, hop: float) -> tuple[np.ndarray, np.ndarray]:
    reaction, action = np.zeros(n_bins), np.zeros(n_bins)
    if not available():
        return reaction, action
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "a.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000",
                        str(wav)], check=True)
        try:
            rows = _classify(wav)
        except Exception as e:
            log.warning("sound classification failed: %s", e)
            return reaction, action
    for start, dur, scores in rows:
        r = max((v for k, v in scores.items() if REACTION.search(k)), default=0.0)
        a = max((v for k, v in scores.items() if ACTION.search(k)), default=0.0)
        i0, i1 = int(start / hop), int((start + dur) / hop) + 1
        reaction[i0:i1] = np.maximum(reaction[i0:i1], r)
        action[i0:i1] = np.maximum(action[i0:i1], a)
    return reaction, action


def top_labels(video: Path, seconds: float = 30.0) -> list[tuple[str, float]]:
    """For `check`: classify the first N seconds of a file and return the strongest labels."""
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "a.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-t", str(seconds), "-i", str(video), "-vn", "-ac", "1",
                        "-ar", "16000", str(wav)], check=True)
        best: dict[str, float] = {}
        for _s, _d, scores in _classify(wav):
            for k, v in scores.items():
                best[k] = max(best.get(k, 0.0), v)
    return sorted(best.items(), key=lambda kv: -kv[1])[:5]
