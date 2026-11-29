"""Keeps the Mac healthy for 24/7 clipping.

Hourly: samples the Mac's health (disk, memory pressure, swap, CPU load, power, thermal throttling, uptime,
sleep settings, the clipper's own memory) into data/health.jsonl.
Daily: deletes the clipper's own leftovers (orphaned recordings, scratch files, old clip files) and records
what it freed in data/maintenance.jsonl. It only ever touches files inside data/.
The weekly review reads both files.
"""
from __future__ import annotations

import json
import logging
import os
import platform
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger("maintenance")
DAY = 86400


def _run(cmd: list[str], timeout: int = 15) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def sample_health(data_dir: Path) -> dict:
    h: dict = {"ts": time.time()}
    du = shutil.disk_usage("/")
    h["disk_free_gb"] = round(du.free / 1e9, 1)
    h["disk_used_pct"] = round(100 * du.used / du.total, 1)
    h["clipper_data_gb"] = round(sum(f.stat().st_size for f in data_dir.rglob("*") if f.is_file()) / 1e9, 2)
    try:
        h["load_1m"], h["load_15m"] = round(os.getloadavg()[0], 2), round(os.getloadavg()[2], 2)
    except OSError:
        pass
    h["cpus"] = os.cpu_count()
    h["clipper_rss_mb"] = None
    rss = _run(["ps", "-o", "rss=", "-p", str(os.getpid())]).strip()
    if rss.isdigit():
        h["clipper_rss_mb"] = round(int(rss) / 1024)
    if platform.system() != "Darwin":
        return h
    m = re.search(r"free percentage:\s*(\d+)%", _run(["memory_pressure", "-Q"]))
    h["mem_free_pct"] = int(m.group(1)) if m else None
    m = re.search(r"used = ([\d.]+)M", _run(["sysctl", "-n", "vm.swapusage"]))
    h["swap_used_mb"] = round(float(m.group(1))) if m else None
    m = re.search(r"sec = (\d+)", _run(["sysctl", "-n", "kern.boottime"]))
    h["uptime_days"] = round((time.time() - int(m.group(1))) / DAY, 1) if m else None
    batt = _run(["pmset", "-g", "batt"])
    h["on_ac_power"] = "AC Power" in batt if batt else None
    m = re.search(r"(\d+)%", batt)
    h["battery_pct"] = int(m.group(1)) if m else None
    therm = _run(["pmset", "-g", "therm"])
    m = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", therm)
    h["cpu_speed_limit_pct"] = int(m.group(1)) if m else 100
    h["thermal_warning"] = bool(re.search(r"warning level (?!has not)", therm, re.I)) and "No thermal" not in therm
    settings = _run(["pmset", "-g"])
    m = re.search(r"^\s*sleep\s+(\d+)", settings, re.M)
    h["system_sleep_min"] = int(m.group(1)) if m else None      # 0 = never sleeps
    h["sleep_disabled"] = bool(re.search(r"SleepDisabled\s+1", settings))
    return h


def cleanup(data_dir: Path, db, cfg: dict, now: float | None = None) -> dict:
    """Delete the clipper's own leftovers. Never touches anything outside data_dir."""
    now = now or time.time()
    freed, removed = 0, {}

    def rm(p: Path, why: str):
        nonlocal freed
        try:
            p = p.resolve()
            if data_dir.resolve() not in p.parents or not p.is_file():
                return
            size = p.stat().st_size
            p.unlink()
            freed += size
            removed[why] = removed.get(why, 0) + 1
        except FileNotFoundError:
            pass

    # recordings: normally deleted right after analysis; anything older than 6 h is an orphan from a crash
    for f in (data_dir / "segments").rglob("*"):
        if f.is_file() and now - f.stat().st_mtime > 6 * 3600:
            rm(f, "orphaned recordings")
    for d in sorted((data_dir / "segments").glob("*"), reverse=True):
        if d.is_dir() and not any(d.iterdir()) and now - d.stat().st_mtime > DAY:
            d.rmdir()
    # scratch: caption frames, VOD downloads, test renders
    for sub in ("work", "jobs"):
        for f in (data_dir / sub).rglob("*"):
            if f.is_file() and now - f.stat().st_mtime > cfg.get("scratch_days", 2) * DAY:
                rm(f, "scratch files")
        for d in sorted((data_dir / sub).rglob("*"), key=lambda p: -len(p.parts)):
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
    # clip videos: binned ones after a few days. Posted ones are handled by delete_posted_videos (hourly), which
    # waits until every platform has its link: deleting by age broke YouTube/TikTok catch-up (22 Nov 2026).
    rules = [("('rejected','expired','failed')", cfg.get("binned_clip_days", 3), "binned clip videos")]
    for statuses, days, why in rules:
        for c in db.all(f"SELECT id, file, preview FROM clips WHERE status IN {statuses} AND created_at < ?",
                        (now - days * DAY,)):
            for k in ("file", "preview"):
                if c.get(k):
                    rm(Path(c[k]), why)
    try:
        db.q("PRAGMA optimize")
    except Exception:
        pass
    return {"ts": now, "freed_mb": round(freed / 1e6, 1), "removed": removed}


CATCH_UP_HOURS = 72   # the poster stops catching a clip up on a platform after this (poster.backlog)


def posted_done(db, clip: dict, platforms: list[str], x_max: float, now: float) -> bool:
    """True once a posted clip's video is no longer needed: every platform it's meant for has its link
    (and no post is still waiting for its result), or the catch-up window has closed."""
    rows = db.all("SELECT platform, ok, error FROM posts WHERE clip_id=?", (clip["id"],))
    if any(r["ok"] and r["error"] == "pending" for r in rows):
        return False                                     # Post for Me is still publishing it
    if now - (clip.get("posted_at") or clip.get("created_at") or now) > CATCH_UP_HOURS * 3600:
        return True                                      # too late to catch up anywhere it's missing
    reached = {r["platform"] for r in rows if r["ok"]}
    needed = [p for p in platforms if not (p == "x" and (clip.get("duration") or 0) > x_max)]
    return all(p in reached for p in needed)


def delete_posted_videos(data_dir: Path, db, cfg: dict, now: float | None = None) -> dict:
    """Delete the video and preview of every clip that has finished posting. The links stay in the database.
    Runs every hour, so a clip's video is gone within an hour of reaching its last platform."""
    now = now or time.time()
    p = cfg.get("posting", {})
    platforms = list(p.get("platforms") or ["tiktok", "instagram", "youtube", "x"])
    x_max = float(p.get("x_max_seconds", 140))
    freed, n = 0, 0
    for c in db.all("SELECT id, file, preview, duration, posted_at, created_at FROM clips WHERE status='posted'"):
        if not any(c.get(k) and Path(c[k]).is_file() for k in ("file", "preview")):
            continue                                     # already deleted
        if not posted_done(db, c, platforms, x_max, now):
            continue
        for k in ("file", "preview"):
            f = Path(c[k]) if c.get(k) else None
            try:
                if f and data_dir.resolve() in f.resolve().parents and f.is_file():
                    freed += f.stat().st_size
                    f.unlink()
                    n += 1
            except FileNotFoundError:
                pass
    return {"freed_mb": round(freed / 1e6, 1), "files": n}


def _append(path: Path, row: dict, keep_days: int = 60):
    rows = []
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                r = json.loads(line)
                if r.get("ts", 0) > time.time() - keep_days * DAY:
                    rows.append(line)
            except ValueError:
                pass
    rows.append(json.dumps(row))
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(rows) + "\n")
    tmp.replace(path)


class Maintenance(threading.Thread):
    def __init__(self, cfg, db):
        super().__init__(daemon=True, name="maintenance")
        self.cfg, self.db, self.stop_evt = cfg, db, threading.Event()
        self.last_cleanup = 0.0

    def run(self):
        self.stop_evt.wait(120)                       # let the clipper settle after a start
        while not self.stop_evt.is_set():
            m = self.cfg.raw.get("maintenance", {})
            d = self.cfg.data_dir
            try:
                h = sample_health(d)
                _append(d / "health.jsonl", h)
                if h.get("disk_free_gb") is not None and h["disk_free_gb"] < m.get("low_disk_gb", 30):
                    log.warning("low disk space: %.0f GB free", h["disk_free_gb"])
                if h.get("on_ac_power") is False:
                    log.warning("Mac is running on battery (%s%%): plug it in", h.get("battery_pct"))
            except Exception as e:
                log.warning("health sample failed: %s", e)
            if m.get("delete_posted_videos", True):
                try:
                    res = delete_posted_videos(d, self.db, self.cfg.raw)
                    if res["files"]:
                        log.info("deleted %d posted clip files, freed %.1f MB", res["files"], res["freed_mb"])
                        _append(d / "maintenance.jsonl", {"ts": time.time(), "freed_mb": res["freed_mb"],
                                                           "removed": {"posted clip videos": res["files"]}},
                                keep_days=90)
                except Exception as e:
                    log.warning("deleting posted clip videos failed: %s", e)
            if time.time() - self.last_cleanup > DAY:
                try:
                    res = cleanup(d, self.db, m)
                    _append(d / "maintenance.jsonl", res, keep_days=90)
                    self.last_cleanup = time.time()
                    log.info("daily cleanup freed %.1f MB %s", res["freed_mb"], res["removed"])
                except Exception as e:
                    log.warning("cleanup failed: %s", e)
            self.stop_evt.wait(m.get("sample_minutes", 60) * 60)

    def stop(self):
        self.stop_evt.set()
