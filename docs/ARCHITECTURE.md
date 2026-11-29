# Blackframe clipping agent: architecture

An always-on Python service that turns live gaming streams into short vertical videos and publishes them to
TikTok, YouTube Shorts, Instagram Reels and X, with a person approving every clip first.

## Pipeline

```
live check ──► record 10-min segments ──► score signals ──► Claude judge ──► render 9:16 ──► human approval ──► publish
(Twitch, Kick,   (Streamlink)             (audio, laughter,   (rubric, JSON)   (FFmpeg,        (Discord ✅ or      (Post for Me API,
 YouTube APIs)                             chat speed, hype)                    OpenCV facecam) local dashboard)    4 platforms)
```

| Stage | Module | What it does |
|---|---|---|
| Live detection | `clipper/platforms/` | Polls Twitch Helix, Kick and the YouTube Data API; a quota-free page probe with an API fallback for YouTube. |
| Recording | `clipper/recorder.py` | Streamlink records each live stream in 10-minute segments; live chat is read over WebSocket/IRC/API. |
| Signals | `clipper/analyze.py`, `clipper/sounds.py` | Loudness, laughter/cheer detection, chat speed and hype words pick up to 6 candidate moments per segment. |
| AI judge | `clipper/analyze.py` | Claude scores candidates against a rubric and returns clip boundaries, hook, caption and title as JSON. |
| Rendering | `clipper/render.py`, `clipper/framing.py` | FFmpeg cuts and renders 9:16; YuNet face detection keeps the facecam and gameplay in frame; burned-in captions. |
| Review | `clipper/gui.py`, `clipper/notify.py` | Local dashboard (localhost only) and a Discord bot; nothing is published without approval. |
| Publishing | `clipper/poster.py` | Posts through the Post for Me API within each platform's daily limits, with spacing, catch-up queues and duplicate guards. |
| Campaigns and money | `clipper/money.py` | Applies paid-campaign rules (hashtags, disclosure, platforms) and tracks views toward payout thresholds. |
| Operations | `clipper/maintenance.py`, `clipper/health.py`, `clipper/logjson.py` | Hourly health samples, disk guard, clean-up, crash recovery, text and JSON logs. |

## Context and token management

The judge is the only paid step, so its context is budgeted:

- **Two-stage routing.** Claude Haiku screens every segment; Claude Sonnet re-checks only the moments that pass and
  writes their captions. About 1 segment in 4 reaches Sonnet.
- **Smaller context per call.** Each candidate carries two 448-pixel frames, its transcript lines and a 20-message
  chat sample, instead of three larger frames and 25 messages. The prompt states the score bar, so the model writes
  full captions only for moments that will be kept.
- **Bounded output.** Skipped moments get a reason of at most 6 words; output is JSON with one retry if it is malformed.
- **Spend control.** Tokens and dollars are recorded per model per day in `data/llm_usage.json`. Past the daily
  budget the re-check stops; past twice the budget, judging stops until midnight and Discord is told.

Result: AI cost fell from about $20 a day to about $1.40–$1.65 a day (Nov 2026), with the approval rate unchanged.

## Reliability and safety

- **Idempotent publishing.** A YouTube error that can arrive after a successful upload is never retried. Before
  every upload the clipper checks for the same clip or title on the channel. At most 3 attempts per clip per platform.
- **Platform limits.** Daily caps per platform stay under each API's own limit; extra clips post elsewhere at once
  and catch up later, best first.
- **Secrets.** All keys live in `.env` (never committed; see `.env.example`). Stored API responses have access
  tokens scrubbed, the JSON log masks keys, and the dashboard listens on localhost only.
- **Recovery.** On restart, posts in flight get their results collected and half-posted clips are requeued.

## Development process

- Built with Claude Code: requirements and review by the owner, AI-generated changes checked against tests before release.
- About 180 automated tests (`pytest`): unit, integration (real FFmpeg/SQLite, fake services), end-to-end on a
  simulated stream, plus live tests run on the Mac. Every production fix adds a regression test.
- Changes go in through feature branches and pull requests; GitHub Actions runs the offline suite on every PR.
- Releases: `./clipperctl update` syncs the code, installs dependencies and restarts the launchd service.
