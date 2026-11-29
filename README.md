# Blackframe clipping agent

An AI agent that watches live gaming streams, uses Claude to pick and caption the best moments, and publishes
approved short videos to TikTok, YouTube Shorts, Instagram Reels and X. How it works, how token use is kept down,
and how it stays safe: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Tests run on every pull request.

The rest of this file is the operator's guide.

## GTA 6 Clipper: operator's guide

The pipeline from the video, finished: **detect live → Discord alert → Streamlink records 10-minute chunks →
laughter / chat / emoji / loudness scoring → clip with 35–45 s of build-up → approve in Discord or the
dashboard → Post for Me posts to TikTok, Instagram Reels and YouTube Shorts.** Runs 24/7 on your M4 Pro MacBook.

The full system map, build plan and test report is in the doc "GTA 6 Clipper: System Map, Build Plan & Test Report".

## Daily use: the dashboard

Open the **GTA6 Clipper** app (Spotlight or ~/Applications), or go to **http://localhost:8787**.

| Tab | What it's for |
|---|---|
| Review | Each clip as a phone-shaped preview. Edit the caption, hashtags or YouTube title, then **Approve and post** or **Bin**. Keys: ← → to move, A to approve, X to bin, Space to play. |
| Live | Who's live, on what, whether it's GTA 6 and recording, viewers, chat speed, clips made. Pause or resume a streamer. **Check now** forces a check. |
| Posted | Account slots used today, clips waiting for a slot, and links to everything posted. |
| Money | **Submit these links now** (campaign posts still inside their 30-minute window), **progress to each platform's payout** (followers and views against the thresholds), and the **campaigns** you've joined: add, edit, switch on or off. |
| Tools | **Clip a past stream** (any Twitch/Kick/YouTube VOD link or file), **Post your own video**, **Send test post**, **Check connections**, **Run tests**. |
| Settings | Review vs auto-post, posts per day, spacing, GTA-only, Claude on/off, minimum score, build-up seconds, watermark. Saved instantly. |
| Logs | The live log. |

Discord still works alongside it: ✅ / ❌ on a clip in #clips does the same as the dashboard buttons.

## Making money

The plan and the reasoning are in the doc "Blackframe monetisation plan". In the clipper:

- **Campaigns.** Join a campaign on its own site (Content Rewards etc.), read the brief, then add it in Money →
  Campaigns with the caption text the brief requires and switch it on. From then on that streamer's clips show a
  campaign badge in Review, post soon after you approve them (10-minute gap instead of 35), carry the disclosure
  and required text on the campaign's platforms, and Discord pings you in #posted with each link and a deadline.
  Submit the link on the campaign page within 30 minutes, then press **Mark submitted**.
- **Progress.** Every 6 hours the clipper reads each account's post views from Post for Me and shows how close each
  platform is to its payout programme. You get one Discord ping when an account qualifies. Follower counts Post for
  Me doesn't share can be typed in on the same tab. If a card says "no feed access", press **Allow view stats** and
  approve it in the tab that opens.
- **Your own videos.** Tools → Post your own video: upload a clip you made, write the on-screen headline and a few
  words about it. It is framed 9:16, captioned, given a written caption by Claude, and sent to Review.

## Terminal commands (`cd ~/gta6-clipper`)

| Command | What it does |
|---|---|
| `./clipperctl install` | Start the 24/7 service (starts at login, restarts if it crashes) and open the dashboard |
| `./clipperctl open` | Open the dashboard |
| `./clipperctl status` / `logs` | Is it running, recent clips / live log |
| `./clipperctl check` | Test every key and account |
| `./clipperctl selftest` | Run all four test layers; output saved to ~/Documents/gta6-clipper/selftest-output.txt |
| `./clipperctl test-post` | Real end-to-end post (private / Story) after your ✅ |
| `./clipperctl update` | Copy the latest version from ~/Documents/gta6-clipper and install new packages |
| `./clipperctl restart` / `stop` / `uninstall` | Service control |

## Tests (the testing pyramid)

```
                 live (12)   real Twitch/Kick/YouTube/Post for Me/Discord/Claude + Mac GPU, classifier, encoder
              e2e (1)        simulated live stream → recorded → clipped → approved in dashboard → posted → ended
        integration (17)     real ffmpeg, recorder, SQLite, HTTP dashboard; outside services faked
   unit (60)                 scoring, trimming, build-up, filters, settings, parsers, review rules, limits
```

Offline layers block the network and remove all keys, so tests can never post or spend credit.

## Keep the Mac awake 24/7
Plugged in · System Settings → Battery → Options → *Prevent automatic sleeping on power adapter when the display
is off* · lid open (or `sudo pmset -a disablesleep 1`) · turn off auto-install of macOS updates · 30 GB+ free.

## Files
```
clipper/app.py       orchestrator: monitor, sessions, worker, dashboard state
clipper/platforms/   twitch.py · kick.py · youtube.py (live checks + chat)
clipper/recorder.py  streamlink → ffmpeg 10-min chunks
clipper/analyze.py   loudness + chat + emoji + laughter curves → peaks → Whisper → Claude judge
clipper/sounds.py    Apple sound classifier (laughter, screams, cheers, gunfire)
clipper/render.py    9:16 layouts, word-by-word captions, title card, VideoToolbox encoding
clipper/notify.py    Discord bot (alerts, previews, ✅/❌) + Telegram
clipper/poster.py    Post for Me posting with limits, campaign captions + submit pings
clipper/money.py     campaigns, platform thresholds, view tracking
clipper/gui.py + static/index.html   the dashboard
clipper/jobs.py      VOD clipping, your own videos, test post, checks, self-test
clipper/health.py    connection checks
tests/               unit · integration · e2e · live
```
