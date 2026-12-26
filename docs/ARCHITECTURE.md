# Blackframe: architecture

One Python process on a Mac, kept running by launchd. It holds the dashboard, the background jobs and the poster.
State is SQLite plus JSON files in `data/`, which is never committed.

The live-stream clipping agent this grew from is documented on the
[`clipping-agent`](https://github.com/Tomi419/blackframe/blob/clipping-agent/docs/ARCHITECTURE.md) branch.

## Modules

| Module | What it does |
|---|---|
| `clipper/app.py` | Starts everything and reloads settings when they change |
| `clipper/studio.py` | AI video projects: script, scenes, voice, and building the finished video |
| `clipper/higgsfield.py` | Drives the Higgsfield command line tool: prices, jobs, sign-in |
| `clipper/analyze.py` | Finds moments in long videos, Claude judge, caption writing, token budget |
| `clipper/sounds.py` | Laughter and cheer detection (macOS sound classifier) |
| `clipper/render.py` | 9:16 layouts, word-by-word captions, encoding |
| `clipper/posts.py` | What each platform accepts, and the exact text and labels it gets |
| `clipper/poster.py` | Schedule, queue, limits, catch-up, duplicate guards, Post for Me API |
| `clipper/jobs.py` | Background jobs: imports, cutting long videos, reformatting |
| `clipper/gui.py` | Local dashboard and its JSON API |
| `clipper/notify.py` | Discord alerts and ✅/❌ approval |
| `clipper/money.py` | Views and progress towards payout programmes |
| `clipper/maintenance.py`, `health.py`, `logjson.py` | Health samples, clean-up, connection checks, JSON logs |

## Making a video

1. **Plan.** One Haiku call returns the script, scene descriptions and post text as JSON.
2. **Quote.** Each missing scene is priced. Scenes already being made cost nothing more.
3. **Approve and make.** The price is checked again before anything is created. If it is above the approved amount or
   the balance, nothing is made. Each scene's recipe is fixed at that point, so a later edit can't change what was
   approved.
4. **Collect.** Two scenes are made at a time. The job ID is saved immediately, so work resumes after a restart. One
   scene failing doesn't lose the others.
5. **Build.** FFmpeg renders each scene to the same 9:16 format and joins them with a macOS voice and timed captions.
   The result is saved as a draft.

## Token and cost control

- **Two-stage routing.** When a long video is cut, Haiku screens every moment and Sonnet re-checks only those that pass.
- **Small context.** Each candidate carries its transcript and two small frames. Long videos are read in 10-minute
  pieces, with a cap on pieces per video.
- **Daily budget.** Past it the re-check stops; past twice it, Claude calls stop until midnight.
- **Failure means skip.** If the judge is unavailable, the piece is skipped, so unjudged clips don't reach review.

## Reliability and safety

- **No blind retries.** Some YouTube errors arrive after the upload has succeeded. Only errors that prove nothing was
  uploaded are retried, and the channel is checked for the same video first.
- **Partial failure.** If one platform is full or fails, the post still goes to the others and that one catches up.
- **Local dashboard.** It binds to 127.0.0.1, needs a custom header on writes to block cross-site requests, and checks
  the Host header to block DNS rebinding.
- **Secrets.** Keys live in `.env`. Tokens are scrubbed from stored API responses and masked in the JSON log.

## Known limits

- Voices, the sound classifier and the background service need macOS.
- It is a single process for a single user, by design.
