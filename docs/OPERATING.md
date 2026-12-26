# Operating Blackframe

One place to post anything (videos, AI videos, photos, words) to TikTok, Instagram, YouTube and X. It runs 24/7
on the Mac and opens at **http://localhost:8787**.

| Tab | What it's for |
|---|---|
| AI video | An idea becomes a script, then scenes, then a finished vertical video with a voice and captions. |
| New post | Add media, write a caption (or let Claude write it), choose platforms, label it as AI or paid, then queue it, pick a time or post now. Each platform says why if it can't take the post, and shows the exact text it will get. |
| Drafts | Posts you saved, and clips cut from long videos, waiting for you. |
| Schedule | The next seven days and everything still to go out. |
| Posted | Links, views and failures. Retry a platform that failed, or use a post again. |
| Library | Your photos and videos (the folder is `data/inbox`). Upload, import from a link, or cut a long video into clips. |
| Results | Best posts, best posting times and progress towards each platform's payout programme. |
| Tools | Connection check, test post, self-test, background jobs and the log. |
| Settings | Posting times, limits, what Blackframe is about, watermark, connected accounts and API keys. |

**How posts go out.** A post with a time goes out at that time. A queued post takes the next free posting time, one
post per time, oldest first. If a platform is full or fails, the post still goes to the others and that platform
catches up within three days. A scheduled post more than 12 hours late goes back to Drafts instead.

**Making AI videos.** Write an idea (or ask for some). Claude turns it into a script and a description of each scene,
for a fraction of a cent. Each scene is a video clip or a "moving picture" (a still with a slow zoom, far cheaper).
Higgsfield makes them with the credits of the plan you already have, through its official command line tool. You see
the price and approve it every time, and nothing is made if it has gone up. A scene that was already paid for is
picked up again after a restart, not bought twice. You can also use your own files for any scene. "Build video" joins
everything into one 9:16 video with one of the Mac's free voices and word-by-word captions, and saves it in Drafts.
The models on offer are listed under `studio` in `config.yaml`.

To set it up: AI video tab, "Install it", then "Sign in" (Higgsfield's own page opens in your browser).

**The ending.** Every video shows a question and a reason to follow over its last 3 seconds. New post has it ticked for
a single video, "Write it for me" words it to fit, and AI videos and clips from long videos get it when they're made.
Untick it (or empty both boxes on an AI video) to leave it out. A file named `..._end` already has it and is left alone.

**AI labels.** "Made with AI" is ticked on new posts by default (Settings, Posting). TikTok and YouTube get their AI
label from it. Instagram and X have no such setting in Post for Me, so for a video that looks real, add Instagram's
label in its app and say it in the caption on X.

Your library files are never changed or deleted by the app. Copies it renders are deleted once posted everywhere.

Quicker ways round: Cmd+K searches every page, draft, video and file. Cmd+Return adds the post you're writing to the
queue. Pasting a copied picture or video on New post or Library adds it. Deleting or queueing drafts can be undone from
the message that appears, several drafts can be ticked and queued together, and a free time on Schedule starts a post for it.

## Terminal (`cd ~/Claude-Projects/blackframe-clipper`)

| Command | What it does |
|---|---|
| `./clipperctl install` | Start the 24/7 service and open the dashboard |
| `./clipperctl status` / `logs` | Is it running, recent posts / live log |
| `./clipperctl check` | Test every key and account |
| `./clipperctl selftest` | Run the tests (add `--live` to also call the real services; nothing is posted) |
| `./clipperctl test-post` | A real test post (private, or a Story) after your ✅ |
| `./clipperctl update` | Install the version in `~/Claude-Projects/blackframe-clipper-source` and restart. The old one is kept in `backups/` |
| `./clipperctl restart` / `stop` / `uninstall` | Service control |

## Keep the Mac awake
Plugged in · System Settings → Battery → Options → *Prevent automatic sleeping on power adapter when the display
is off* · lid open · 30 GB+ free.

## Files
```
clipper/app.py       starts everything
clipper/posts.py     what each platform takes, and the exact text and labels it gets
clipper/poster.py    schedule, queue, limits, catching up, Post for Me
clipper/studio.py    AI videos: script, scenes, voice, building the video
clipper/higgsfield.py  the Higgsfield tool: prices, making clips, sign-in
clipper/jobs.py      imports, cutting long videos, reformatting, test post
clipper/analyze.py   finds moments in long videos, writes captions (Claude)
clipper/render.py    9:16 video, word-by-word captions, headline
clipper/money.py     views and payout progress
clipper/gui.py + static/index.html   the dashboard
data/studio/         your AI video projects
data/clipper.db      every post and its links, including the ones from before the hub
```
