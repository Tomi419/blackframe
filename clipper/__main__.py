"""CLI.

  python -m clipper run                         # 24/7: monitor → record → clip → post
  python -m clipper check                       # verify every key/account before going live
  python -m clipper test-clip VOD.mp4 --streamer "Kai Cenat" [--post]   # dry-run on any video
  python -m clipper status                      # queue + recent clips
  python -m clipper transcribe VIDEO            # print a timestamped transcript of any video
  python -m clipper approve 12 | reject 12      # manual review without the Discord bot
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

import requests

from .config import Config


def cmd_check(cfg: Config) -> bool:
    from .health import print_checks, run_checks
    return print_checks(run_checks(cfg))


def cmd_test_clip(cfg: Config, video: str, streamer: str, post: bool):
    from .app import App
    app = App(cfg)
    s = next((x for x in cfg.streamers if x.name.lower() == streamer.lower()), cfg.streamers[0])
    src = Path(video)
    seg_start = time.time()
    picks = app.analyzer.analyze(src, seg_start, [], {"streamer": s.name, "game": "GTA 6", "title": src.stem})
    print(f"{len(picks)} picks")
    for p in picks:
        clip = app.make_clip(s, 0, "file", src, seg_start, p)
        print(f"  #{clip['id']} {p['start']:.1f}-{p['end']:.1f}s score {clip['score']:.0f} · {clip['hook']}\n"
              f"     → {clip['file']}")
        if not post:
            app.db.set_clip(clip["id"], status="rejected")   # keep test clips out of the post queue


def cmd_test_post(cfg: Config, wait_min: int = 15):
    """End-to-end test: render a test clip → #clips with ✅/❌ → on your ✅ post it via Post for Me
    (TikTok + YouTube PRIVATE, Instagram as a 24h Story) → links to #posted."""
    from .db import DB
    from .jobs import run_test_post
    from .notify import Notifier
    run_test_post(cfg, DB(cfg.data_dir / "clipper.db"), Notifier(cfg), print, wait_min)


def cmd_transcribe(cfg: Config, video: str):
    from .analyze import load_audio, transcribe, words_to_lines
    words = transcribe(load_audio(Path(video)), 0.0, cfg["analysis"])
    print("\n".join(words_to_lines(words, max_words=20)) or "(no speech found)")


def cmd_status(cfg: Config):
    from .db import DB
    db = DB(cfg.data_dir / "clipper.db")
    for r in db.all("SELECT id,streamer,status,score,hook,created_at FROM clips ORDER BY id DESC LIMIT 25"):
        print(f"#{r['id']:<4} {time.strftime('%d %b %H:%M', time.localtime(r['created_at']))}  "
              f"{r['status']:<15} {r['score']:>3.0f}  {r['streamer']:<11} {r['hook']}")


def main():
    # tools pip-installed into the venv (streamlink, yt-dlp) must be on PATH however we're launched
    import os
    os.environ["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")
    ap = argparse.ArgumentParser(prog="clipper")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("check")
    sub.add_parser("status")
    t = sub.add_parser("test-clip")
    t.add_argument("video")
    t.add_argument("--streamer", default="Kai Cenat")
    t.add_argument("--post", action="store_true", help="queue the results for real posting")
    sub.add_parser("transcribe").add_argument("video")
    sub.add_parser("test-post")
    st = sub.add_parser("selftest")
    st.add_argument("--live", action="store_true", help="also call the real services")
    for c in ("approve", "reject"):
        sub.add_parser(c).add_argument("clip_id", type=int)
    a = ap.parse_args()

    from logging.handlers import RotatingFileHandler
    from .config import ROOT
    (ROOT / "logs").mkdir(exist_ok=True)
    handlers = [logging.StreamHandler(sys.stdout)]
    if a.cmd == "run":
        handlers.append(RotatingFileHandler(ROOT / "logs" / "clipper.log", maxBytes=20_000_000, backupCount=5))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)-9s %(message)s",
                        handlers=handlers)
    if a.cmd == "run":                      # structured copy of the same log, one JSON object per line
        from .logjson import json_handler
        logging.getLogger().addHandler(json_handler(ROOT / "logs" / "clipper.jsonl"))
    cfg = Config()
    if a.cmd == "run":
        from .app import App
        App(cfg).run()
    elif a.cmd == "check":
        cmd_check(cfg)
    elif a.cmd == "test-clip":
        cmd_test_clip(cfg, a.video, a.streamer, a.post)
    elif a.cmd == "selftest":
        import subprocess
        from .config import ROOT as R
        args = [sys.executable, "-m", "pytest", "tests", "-p", "no:cacheprovider", "-q"]
        sys.exit(subprocess.call(args + ([] if a.live else ["-m", "not live"]), cwd=R))
    elif a.cmd == "test-post":
        cmd_test_post(cfg)
    elif a.cmd == "transcribe":
        cmd_transcribe(cfg, a.video)
    elif a.cmd == "status":
        cmd_status(cfg)
    elif a.cmd in ("approve", "reject"):
        from .db import DB
        DB(cfg.data_dir / "clipper.db").set_clip(a.clip_id, status="approved" if a.cmd == "approve" else "rejected")
        print(f"clip #{a.clip_id} {a.cmd}d")


if __name__ == "__main__":
    main()
