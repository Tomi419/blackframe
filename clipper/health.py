"""Health checks: every external dependency, as structured results (CLI prints them, dashboard shows them)."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import requests

from .config import Config


def run_checks(cfg: Config, send_discord: bool = True) -> list[dict]:
    from .notify import DiscordBot
    from .poster import PostForMe

    e, out = cfg.env, []

    def add(group, name, ok, detail="", fix=""):
        out.append({"group": group, "name": name, "ok": bool(ok), "detail": str(detail)[:300], "fix": fix})

    g = "Posting"
    try:
        accs = PostForMe(e("POST_FOR_ME_API_KEY")).accounts()
        add(g, "Post for Me key", True, f"{len(accs)} accounts")
        api = PostForMe(e("POST_FOR_ME_API_KEY"))
        for plat in cfg["posting"]["platforms"]:
            mine = [a for a in accs if a.get("platform") == plat]
            add(g, plat.title(), mine, ", ".join(f"@{a.get('username')} ({a.get('status')})" for a in mine)
                or "not connected", "" if mine else f"Connect a {plat} account in the Post for Me dashboard")
            if mine:   # the Results tab reads views from each account's feed
                try:
                    api.feed(mine[0]["id"], limit=1)
                    add(g, f"{plat.title()} view stats", True, "readable")
                except Exception as x:
                    add(g, f"{plat.title()} view stats", False, str(x)[:160],
                        "Reconnect this account in Post for Me and allow feed access, so Results can "
                        "count its views")
    except Exception as x:
        add(g, "Post for Me key", False, x, "Paste a new key from app.postforme.dev in Settings")

    g = "AI + Discord"
    if e("ANTHROPIC_API_KEY"):
        try:
            r = requests.post("https://api.anthropic.com/v1/messages",
                              headers={"x-api-key": e("ANTHROPIC_API_KEY"),
                                       "anthropic-version": cfg["analysis"]["llm"].get("anthropic_version",
                                                                                     "2023-06-01")},
                              json={"model": cfg["analysis"]["llm"]["model"], "max_tokens": 5,
                                    "messages": [{"role": "user", "content": "ping"}]}, timeout=30)
            add(g, "Anthropic API", r.ok, "key works" if r.ok else r.text[:200],
                "" if r.ok else "Create a key at console.anthropic.com → API keys (starts sk-ant-api03-)")
        except Exception as x:
            add(g, "Anthropic API", False, x)
    else:
        add(g, "Anthropic API", False, "not set: no written captions, and clips are picked on loudness alone",
            "Add ANTHROPIC_API_KEY to .env")
    bot = DiscordBot(e("DISCORD_BOT_TOKEN"))
    if not e("DISCORD_BOT_TOKEN"):
        add(g, "Discord bot", False, "DISCORD_BOT_TOKEN not set", "Add the bot token to .env")
    else:
        try:
            me = bot.me()
            add(g, "Discord bot", True, f"logged in as {me['username']}")
            d = cfg["discord"]
            for label, key in (("alerts", "alerts_channel"), ("#drafts", "clips_channel"),
                               ("#posted", "posted_channel")):
                try:
                    if send_discord:
                        bot.send(d[key], f"✅ Blackframe connected to {label}")
                    else:
                        bot.req("GET", f"/channels/{d[key]}")
                    add(g, f"Discord {label}", True, "test message sent" if send_discord else "reachable")
                except Exception as x:
                    add(g, f"Discord {label}", False, x, "Give the bot View/Send/Attach/Embed/React permissions")
        except Exception as x:
            add(g, "Discord bot", False, x, "Reset the bot token in the Discord developer portal")

    from .higgsfield import Higgsfield
    hf = Higgsfield().status()
    add(g, "Higgsfield (AI videos)", not hf["error"], hf["error"] or f"{hf['credits'] or 0:g} credits left",
        "Set it up in the AI video tab" if hf["need"] else "")

    g = "Tools"
    for tool in ("ffmpeg", "yt-dlp"):
        add(g, tool, shutil.which(tool), shutil.which(tool) or "not found", "" if shutil.which(tool)
            else "./clipperctl update")
    add(g, "deno (YouTube downloads)", shutil.which("deno"), shutil.which("deno") or "not found",
        "" if shutil.which("deno") else "brew install deno   (yt-dlp needs it to download YouTube videos)")
    from .analyze import pick_backend
    backend = pick_backend(cfg["analysis"])
    try:
        __import__("mlx_whisper" if backend == "mlx" else "faster_whisper")
        add(g, "Speech-to-text", True, backend)
    except ImportError:
        add(g, "Speech-to-text", False, f"{backend} not installed", "Run setup_mac.sh again")
    from . import sounds
    if sounds.available():
        try:
            with tempfile.TemporaryDirectory() as td:
                f = Path(td) / "t.wav"
                subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=880:duration=4",
                                str(f)], check=True)
                labels = sounds.top_labels(f, 4)
            add(g, "Laughter detector", True, f"Apple classifier OK (test tone heard as '{labels[0][0]}')")
        except Exception as x:
            add(g, "Laughter detector", False, x)
    else:
        add(g, "Laughter detector", sys.platform != "darwin",
            "macOS only, skipped" if sys.platform != "darwin" else "pyobjc not installed",
            "" if sys.platform != "darwin" else "./clipperctl update")
    from .render import pick_font, video_encoder_args
    r = cfg["render"]
    add(g, "Caption font", True, pick_font(r["font"]))
    add(g, "Video encoder", True, video_encoder_args(r.get("encoder", "auto"), r["crf"], r["preset"],
                                                     r.get("videotoolbox_bitrate", "10M"))[1])
    return out


def print_checks(results: list[dict]) -> bool:
    group = None
    for r in results:
        if r["group"] != group:
            group = r["group"]
            print(f"\n{group}")
        print(f"  {'✅' if r['ok'] else '❌'} {r['name']:<26} {r['detail']}" + (f"  → {r['fix']}" if r["fix"] and
                                                                              not r["ok"] else ""))
    ok = all(r["ok"] for r in results)
    print("\nAll good ✅" if ok else "\nFix the ❌ items above.")
    return ok
