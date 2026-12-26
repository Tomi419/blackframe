# Blackframe

[![tests](https://github.com/Tomi419/blackframe/actions/workflows/tests.yml/badge.svg)](https://github.com/Tomi419/blackframe/actions/workflows/tests.yml)

A self-hosted hub that makes and publishes short videos. Claude turns an idea into a script and scenes, video models
make the clips, FFmpeg builds the finished 9:16 video, and approved posts go out to TikTok, Instagram, YouTube and X.

> **Looking for the live-stream clipping agent?** Blackframe began in 2026 as an agent that watched live streams on
> Twitch, Kick and YouTube and used Claude to judge and caption the best moments. That version, with its tests and
> architecture notes, is kept on the [`clipping-agent`](https://github.com/Tomi419/blackframe/tree/clipping-agent)
> branch. In December 2026 the project moved to AI-generated video, which is what `main` contains.

```
idea → Claude writes script + scenes (JSON) → price approved → clips made → voice, captions, 9:16 build → draft → approve → schedule → publish
```

## What it does

- **Plans AI videos.** One Claude Haiku call turns an idea into a script, a description of each scene, captions and a
  title, returned as JSON.
- **Asks before it spends.** Every generation is priced first and needs approval. If the price has gone up since,
  nothing is made. Job IDs are saved as soon as they exist, so a restart resumes a paid job instead of buying it twice.
- **Finds clips in long videos.** Loudness and laughter shortlist moments; Claude judges them against a rubric. Haiku
  screens and Sonnet re-checks only what passes. This is carried over from the clipping agent.
- **Publishes safely.** Queue, exact-time scheduling, per-platform limits, catch-up when a platform is full, and retry
  rules designed to avoid duplicate uploads.
- **Labels AI content.** New posts start marked "Made with AI", which sets the TikTok and YouTube labels.

## AI cost control

Text and judging calls share a daily budget. Past it, the Sonnet re-check stops; past twice the budget, all Claude calls
stop until midnight. Tokens and dollars are recorded per model per day.
Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Tests

| Layer | Tests | What it covers |
|---|---|---|
| Unit | 130 | Scheduling, duplicate guards, platform rules, scene planning, spending checks, captions, logging |
| Integration | 25 | Real FFmpeg, SQLite and dashboard HTTP, with outside services faked |
| Live | 7 | Real services, run by hand on the Mac with keys; posts nothing |

Offline tests block the network and remove every key, so they can't post or spend. GitHub Actions runs them on every
pull request.

```bash
pip install -r requirements.txt     # needs ffmpeg on the PATH
python -m pytest --ignore=tests/live
```

## Running it

Built for an Apple Silicon Mac. This is a public copy of the code I run, with my own IDs and data removed.

1. Copy `.env.example` to `.env` and fill in the keys (never commit `.env`).
2. In `config.yaml`, set your Discord channel and user IDs.
3. Run `./setup_mac.sh`, then `./clipperctl install`. The dashboard opens at http://localhost:8787.

Everyday use and commands: [docs/OPERATING.md](docs/OPERATING.md).

## How it was built

Built with Claude Code: I set the requirements, review and test changes, and run and support the service.
Changes to this repo go in through feature branches and pull requests.

The bundled font is Barlow Condensed, under the [SIL Open Font License](clipper/static/ending-OFL.txt).
