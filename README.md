# Blackframe clipping agent

[![tests](https://github.com/Tomi419/blackframe/actions/workflows/tests.yml/badge.svg)](https://github.com/Tomi419/blackframe/actions/workflows/tests.yml)

An AI agent that watches live gaming streams, uses Claude to pick and caption the best moments, and publishes
approved short videos to TikTok, YouTube Shorts, Instagram Reels and X. It runs 24/7 as a macOS service, with a
person approving every clip before it goes out.

```
live check → record 10-min segments → score audio & chat → Claude judge (JSON) → render 9:16 → approve → publish
```

## What it does

- **Finds moments.** Watches streamers on Twitch, Kick and YouTube, records live streams in 10-minute segments and
  scores each one on loudness, laughter, chat speed and hype words.
- **Lets Claude judge them.** The strongest candidates go to the Claude API with a scoring rubric; it returns clip
  boundaries, an on-screen hook, a caption and a title as structured JSON.
- **Renders vertical clips.** FFmpeg cuts a 9:16 video; OpenCV face detection keeps the streamer's facecam and the
  gameplay both in frame; captions are burned in word by word.
- **Keeps a human in the loop.** Each clip goes to a Discord channel and a local dashboard for approval.
- **Publishes safely.** Approved clips post to four platforms through the Post for Me API, within each platform's
  daily limits, with retry rules that can never create a duplicate upload.

## AI cost and context control

The Claude judge is the only paid step, so every call is budgeted. Claude Haiku screens each segment and Claude
Sonnet re-checks only what passes; per-call context is kept lean; tokens and dollars are tracked per model per day;
a daily budget stops spending. AI cost fell from about $20 to about $1.50 a day with the same approval rate.
Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Tests

About 180 automated tests in four layers, run with `pytest`:

| Layer | Tests | What it covers |
|---|---|---|
| Unit | 141 | Scoring, clip trimming, caption rules, platform limits, retry and duplicate guards, campaign rules, structured logging |
| Integration | 20 | Real FFmpeg, SQLite, recorder and dashboard HTTP, with outside services faked |
| End-to-end | 1 | A simulated live stream recorded, clipped, approved and posted |
| Live | 12 | Real Twitch, Kick, YouTube, Post for Me, Discord and Claude (run on the Mac with keys) |

Offline layers block the network and remove every key, so they can never post or spend credit. GitHub Actions
runs them on every pull request.

```bash
pip install -r requirements.txt     # needs ffmpeg on the PATH
python -m pytest --ignore=tests/live
```

## Running it

1. Copy `.env.example` to `.env` and fill in the API keys (never commit `.env`).
2. In `config.yaml`, set the streamers to watch and your Discord channel and user IDs.
3. `./setup_mac.sh`, then `./clipperctl install` to start the service and open the dashboard at http://localhost:8787.

Day-to-day use, commands and settings: [docs/OPERATING.md](docs/OPERATING.md).

## Project layout

```
clipper/app.py         orchestrator: live checks, sessions, workers
clipper/platforms/     Twitch, Kick and YouTube live checks and chat
clipper/recorder.py    Streamlink → FFmpeg 10-minute segments
clipper/analyze.py     signal scoring, transcription, Claude judge, token budget
clipper/render.py      9:16 layouts, captions, encoding
clipper/framing.py     facecam detection (OpenCV YuNet)
clipper/poster.py      publishing, platform limits, catch-up queues, duplicate guards
clipper/notify.py      Discord bot: alerts, previews, ✅/❌ approval
clipper/gui.py         local dashboard
clipper/money.py       paid-campaign rules and view tracking
clipper/logjson.py     structured JSON logging
clipper/maintenance.py health samples, disk guard, clean-up
tests/                 unit · integration · e2e · live
```

## How it was built

Built with Claude Code: I set the requirements, reviewed and tested every change, and run and support the service.
Changes go in through feature branches and pull requests, each with tests.
