"""CLI.

  python -m clipper run                         # 24/7: schedule, queue, dashboard
  python -m clipper check                       # verify every key and account
  python -m clipper status                      # recent posts
  python -m clipper transcribe VIDEO            # print a timestamped transcript of any video
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from .config import Config


def cmd_check(cfg: Config) -> bool:
    from .health import print_checks, run_checks
    return print_checks(run_checks(cfg))


def cmd_test_post(cfg: Config, wait_min: int = 15):
    """End-to-end test: render a test video → Discord with ✅/❌ → on your ✅ post it via Post for Me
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
    for r in db.all("SELECT id,status,hook,yt_title,caption,created_at FROM clips ORDER BY id DESC LIMIT 25"):
        print(f"#{r['id']:<4} {time.strftime('%d %b %H:%M', time.localtime(r['created_at']))}  "
              f"{r['status']:<15} {(r['yt_title'] or r['hook'] or r['caption'] or '')[:60]}")


def main():
    # tools pip-installed into the venv (yt-dlp) must be on PATH however we're launched
    import os
    os.environ["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")
    ap = argparse.ArgumentParser(prog="clipper")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("check")
    sub.add_parser("status")
    sub.add_parser("transcribe").add_argument("video")
    sub.add_parser("test-post")
    st = sub.add_parser("selftest")
    st.add_argument("--live", action="store_true", help="also call the real services")
    a = ap.parse_args()

    from logging.handlers import RotatingFileHandler
    from .config import ROOT
    (ROOT / "logs").mkdir(exist_ok=True)
    handlers = [logging.StreamHandler(sys.stdout)]
    if a.cmd == "run":
        handlers.append(RotatingFileHandler(ROOT / "logs" / "clipper.log", maxBytes=20_000_000, backupCount=5))
        from .logjson import json_handler
        handlers.append(json_handler(ROOT / "logs" / "clipper.jsonl"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)-9s %(message)s",
                        handlers=handlers)
    cfg = Config()
    if a.cmd == "run":
        from .app import App
        App(cfg).run()
    elif a.cmd == "check":
        cmd_check(cfg)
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


if __name__ == "__main__":
    main()
