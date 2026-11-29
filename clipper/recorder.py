"""Streamlink → ffmpeg segmenter. Every closed 10-minute .ts is handed to `on_segment`."""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger("recorder")


class Recorder(threading.Thread):
    def __init__(self, url: str, platform: str, out_dir: Path, segment_s: int, quality: str,
                 on_segment, twitch_disable_ads=True, twitch_oauth="", source_cmd: list[str] | None = None,
                 min_segment_bytes: int = 1_000_000, min_tail_bytes: int = 5_000_000):
        super().__init__(daemon=True, name=f"rec-{out_dir.name}")
        self.url, self.platform, self.out = url, platform, out_dir
        self.segment_s, self.quality, self.on_segment = segment_s, quality, on_segment
        self.ads, self.oauth = twitch_disable_ads, twitch_oauth
        self.source_override = source_cmd   # tests feed a local file through ffmpeg instead of streamlink
        self.min_segment_bytes, self.min_tail_bytes = min_segment_bytes, min_tail_bytes
        self.stop_evt = threading.Event()
        self.procs: list[subprocess.Popen] = []
        self.seen: set[str] = set()
        self.run_walls: dict[str, float] = {}
        out_dir.mkdir(parents=True, exist_ok=True)

    # ── source command ──
    def _source_cmd(self, use_ytdlp: bool):
        if self.source_override:
            return list(self.source_override)
        if use_ytdlp or not shutil.which("streamlink"):
            return ["yt-dlp", "-q", "--no-part", "-f", "best[height<=720]/best", "-o", "-", self.url]
        cmd = ["streamlink", "--stdout", "--loglevel", "warning", "--retry-streams", "5",
               "--retry-open", "3", "--stream-segment-threads", "3"]
        if self.platform == "twitch":
            if self.ads:
                cmd += ["--twitch-disable-ads"]
            if self.oauth:
                cmd += [f"--twitch-api-header=Authorization=OAuth {self.oauth}"]
        return cmd + [self.url, self.quality]

    def run(self):
        failures = 0
        while not self.stop_evt.is_set():
            started = time.time()
            self._run_pipeline(use_ytdlp=failures >= 2)
            if self.stop_evt.is_set():
                break
            failures = failures + 1 if time.time() - started < 60 else 0
            log.info("%s: pipeline ended, restarting in 10s (failures=%d)", self.url, failures)
            self.stop_evt.wait(10)
        self._flush_last()

    def _run_pipeline(self, use_ytdlp: bool):
        # One csv + numbered files per run: names never collide, even when ffmpeg writes several chunks in the
        # same second (catching up after a reconnect). Start times come from ffmpeg's own list (stream time).
        tag = datetime.now().strftime("%Y%m%d-%H%M%S")
        csv = self.out / f"segments_{tag}.csv"
        self.run_walls[csv.name] = time.time()
        src = subprocess.Popen(self._source_cmd(use_ytdlp), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        ff = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
             "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
             "-f", "segment", "-segment_time", str(self.segment_s), "-reset_timestamps", "1",
             "-segment_list", str(csv), "-segment_list_type", "csv",
             "-segment_list_flags", "+live", str(self.out / f"seg_{tag}_%04d.ts")],
            stdin=src.stdout, stderr=subprocess.DEVNULL)
        src.stdout.close()
        self.procs = [src, ff]
        while ff.poll() is None and not self.stop_evt.is_set():
            self._scan(csv)
            time.sleep(1 if self.segment_s < 60 else 3)
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
        try:
            ff.wait(timeout=15)
        except subprocess.TimeoutExpired:
            ff.kill()
        self._scan(csv)

    def _scan(self, csv: Path):
        """ffmpeg appends a line to the csv only once a segment is fully written."""
        if not csv.exists():
            return
        base = self.run_walls.get(csv.name, csv.stat().st_mtime)
        for line in csv.read_text().splitlines():
            parts = [x.strip() for x in line.split(",")]
            name = parts[0]
            if name and name not in self.seen:
                self.seen.add(name)
                p = self.out / name
                try:
                    start = float(parts[1])
                except (IndexError, ValueError):
                    start = 0.0
                if p.exists() and p.stat().st_size > self.min_segment_bytes:
                    self.on_segment(p, base + start)

    def _flush_last(self):
        """Hand over a trailing partial segment that ffmpeg never listed (stream ended mid-chunk)."""
        for p in sorted(self.out.glob("seg_*.ts")):
            if p.name not in self.seen and p.stat().st_size > self.min_tail_bytes:
                self.seen.add(p.name)
                self.on_segment(p, seg_wall_start(p, self.segment_s))

    def stop(self):
        self.stop_evt.set()
        for p in self.procs:
            if p.poll() is None:
                p.terminate()


def seg_wall_start(p: Path, segment_s: int = 600) -> float:
    """seg_<run start>_<index>.ts → run start + index × segment length."""
    m = re.fullmatch(r"seg_(\d{8}-\d{6})(?:_(\d+))?", p.stem)
    if not m:
        return p.stat().st_mtime
    return datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").timestamp() + int(m.group(2) or 0) * segment_s
