"""Finds the streamer's facecam in a clip so the short shows the whole face and the gameplay.

Samples frames across the clip, runs the YuNet face detector (bundled in clipper/models) and keeps the face
that stays in the same place for most of the clip: that's the webcam overlay. Faces that come and go
(GTA characters, people on an in-game phone) are ignored.

Returns a Framing: kind "cam" (facecam overlay over gameplay: stack the cam above the gameplay),
"irl" (the camera is the whole picture: show it all) or None when nothing usable was found.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("framing")
MODEL = Path(__file__).with_name("models") / "yunet.onnx"
_warned = False


@dataclass
class Framing:
    kind: str                 # "cam" | "irl"
    cx: float                 # face centre, fraction of the frame width
    cy: float                 # face centre, fraction of the frame height
    size: float               # face height, fraction of the frame height
    src_w: int
    src_h: int
    frames: int               # in how many sampled frames the face was found

    def cam_box(self, panel_aspect: float) -> tuple[float, float, float, float]:
        """Crop (x, y, w, h as fractions) around the face for a panel of this width/height: the face with
        head-and-shoulders room, kept inside the frame. A facecam overlay is ~3.5 face-heights tall, so a
        3-face-high crop stays inside it."""
        face_px = self.size * self.src_h
        h_px = min(3.0 * face_px, self.src_h)
        w_px = min(h_px * panel_aspect, self.src_w)
        h_px = w_px / panel_aspect
        x = self.cx * self.src_w - w_px / 2
        y = self.cy * self.src_h - h_px * 0.48           # a little more room below the chin than above
        x = min(max(0.0, x), self.src_w - w_px)
        y = min(max(0.0, y), self.src_h - h_px)
        return x / self.src_w, y / self.src_h, w_px / self.src_w, h_px / self.src_h

    def cam_extent(self) -> tuple[float, float]:
        """Rough left/right edges of the webcam overlay (fractions of width): ~3 face-heights each side."""
        half = 3.0 * self.size * self.src_h / self.src_w
        return max(0.0, self.cx - half), min(1.0, self.cx + half)

    def game_window(self, max_zoom: float = 1.45, min_zoom: float = 1.15) -> tuple[float, float]:
        """(zoom, x offset as a fraction) for the gameplay panel: as big as allowed while leaving the
        facecam (already shown above) out of the shot, so no half-face appears in the corner."""
        left, right = self.cam_extent()
        if right <= 0.40:                                  # cam on the left: show the right of the game
            zoom = min(max(1 / (1 - right), min_zoom), max_zoom)
            return zoom, 1 - 1 / zoom
        if left >= 0.60:                                   # cam on the right: show the left
            zoom = min(max(1 / left, min_zoom), max_zoom)
            return zoom, 0.0
        return min_zoom, (1 - 1 / min_zoom) / 2            # cam in the middle: just centre the game


def _frames(src: Path, start: float, dur: float, n: int, out: Path) -> list[Path]:
    """n stills spread across the clip; each is a quick seek, so this doesn't decode the whole clip."""
    paths = []
    for i in range(n):
        t = start + dur * (i + 0.5) / n
        f = out / f"f{i:02d}.jpg"
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(src), "-frames:v", "1",
                            "-vf", "scale=960:-2", str(f)], capture_output=True, timeout=30)
        if r.returncode == 0 and f.exists():
            paths.append(f)
    return paths


def detect(src: Path, start: float, end: float, samples: int = 10) -> Framing | None:
    global _warned
    try:
        import cv2
    except Exception as e:                               # pragma: no cover - only without OpenCV installed
        if not _warned:
            log.warning("OpenCV missing (%s): clips use the whole-frame layout", e)
            _warned = True
        return None
    if not MODEL.exists():
        log.warning("face model missing at %s: clips use the whole-frame layout", MODEL)
        return None
    tmp = Path(tempfile.mkdtemp(prefix="framing-"))
    try:
        paths = _frames(src, start, end - start, samples, tmp)
        try:
            cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)
        except Exception:
            pass
        found: list[list[tuple]] = []
        W = H = 0
        det = None
        for p in paths:
            img = cv2.imread(str(p))
            if img is None:
                continue
            if det is None or (W, H) != (img.shape[1], img.shape[0]):
                H, W = img.shape[:2]
                det = cv2.FaceDetectorYN.create(str(MODEL), "", (W, H), 0.75, 0.3, 50)
            _, faces = det.detect(img)
            found.append([] if faces is None else
                         [((x + w / 2) / W, (y + h / 2) / H, h / H, float(f[-1])) for f in faces
                          for x, y, w, h in [f[:4]]])
        if not found or not W:
            return None
        return pick(found, W, H)
    except Exception as e:
        log.warning("facecam detection failed (%s): using the whole-frame layout", e)
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def pick(found: list[list[tuple]], W: int, H: int, min_share: float = 0.4) -> Framing | None:
    """found: per sampled frame, faces as (cx, cy, height, score) fractions. Keep the face that sits in the
    same spot in most frames (the webcam); return None if no face is steady enough."""
    best, best_n = None, 0
    for frame in found:
        for c in frame:
            near = [min(fr, key=lambda d: abs(d[0] - c[0]) + abs(d[1] - c[1]), default=None) for fr in found]
            near = [d for d in near if d and abs(d[0] - c[0]) < 0.04 and abs(d[1] - c[1]) < 0.06
                    and 0.6 < d[2] / c[2] < 1.6]
            if len(near) > best_n:
                best, best_n = near, len(near)
    if not best or best_n < max(2, min_share * len(found)):
        return None
    med = lambda i: sorted(d[i] for d in best)[len(best) // 2]
    cx, cy, size = med(0), med(1), med(2)
    kind = "irl" if size > 0.22 else "cam"     # a face this big is the whole picture, not an overlay
    return Framing(kind, cx, cy, size, W, H, best_n)
