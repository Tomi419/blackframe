"""Channel watcher: past-video campaigns clip each new upload of their channel automatically."""
import time

from clipper.watcher import ChannelWatcher, channel_ref, iso_seconds


class FakeUploads:
    def __init__(self, vids):
        self.vids, self.calls = vids, []

    def latest(self, channel, n=8):
        self.calls.append(channel)
        return self.vids


class FakeJob:
    def __init__(self, jid):
        self.id, self.status = jid, "running"


class FakeJobs:
    def __init__(self):
        self.started, self.jobs = [], {}

    @property
    def running(self):
        return any(j.status == "running" for j in self.jobs.values())

    def finish(self, status="done"):
        for j in self.jobs.values():
            if j.status == "running":
                j.status = status

    def list(self):
        return [{"kind": "analyze", "status": j.status} for j in self.jobs.values()]

    def start(self, kind, title, fn, *args):
        self.started.append((kind, title, args))
        job = FakeJob(len(self.jobs) + 1)
        self.jobs[job.id] = job
        return job

    def analyze_source(self, *a):
        pass


def make_app(cfg, notifier):
    from clipper.app import App

    class Off:
        def check(self, *a): return None
        def check_many(self, *a): return {}
    app = App(cfg, twitch=Off(), kick=Off(), youtube=Off(), notifier=notifier, start_chat=False)
    app.campaigns.upsert({"id": "core-yt", "name": "CORE pool (YouTube)", "active": True, "platforms": ["youtube"],
                          "streamers": ["StableRonaldo", "Lacy"], "past_videos_only": True,
                          "source_channel": "https://www.youtube.com/@CORE"})
    return app


def vid(i, age_h, secs=1200):
    return {"id": f"v{i}", "url": f"https://www.youtube.com/watch?v=v{i}", "title": f"Video {i}",
            "published": time.time() - age_h * 3600, "seconds": secs}


def test_channel_links_and_durations():
    assert channel_ref("https://www.youtube.com/@CORE/videos") == {"forHandle": "@CORE"}
    assert channel_ref("UCabcdefghijklmnopqrstuv") == {"id": "UCabcdefghijklmnopqrstuv"}
    assert iso_seconds("PT1H2M3S") == 3723 and iso_seconds("PT45S") == 45


def test_new_uploads_are_clipped_one_at_a_time_and_never_twice(cfg, notifier):
    app, jobs = make_app(cfg, notifier), FakeJobs()
    yt = FakeUploads([vid(1, 24 * 10), vid(2, 30), vid(3, 2), vid(4, 1, secs=5 * 3600)])
    w = ChannelWatcher(app, jobs, uploads=yt)
    assert w.tick() == ["https://www.youtube.com/watch?v=v2"]           # 10-day-old back catalogue skipped
    kind, title, args = jobs.started[0]
    assert kind == "analyze" and args[0].endswith("v2") and args[1] == "StableRonaldo" and args[4] is True and args[5] == "core-yt"
    assert w.tick() == []                                               # waits for the running job
    jobs.finish()
    assert w.tick() == ["https://www.youtube.com/watch?v=v3"]
    jobs.finish()
    assert w.tick() == [] and len(jobs.started) == 2                    # 5-hour video skipped, nothing repeats
    w2 = ChannelWatcher(app, jobs, uploads=yt)                          # survives a restart
    assert w2.tick() == []


def test_switched_off_campaign_or_no_channel_watches_nothing(cfg, notifier):
    app, jobs = make_app(cfg, notifier), FakeJobs()
    c = app.campaigns.get("core-yt")
    app.campaigns.upsert({**c, "active": False})
    yt = FakeUploads([vid(1, 1)])
    assert ChannelWatcher(app, jobs, uploads=yt).tick() == [] and yt.calls == []


def test_a_failed_video_is_retried_then_given_up_on(cfg, notifier):
    app, jobs = make_app(cfg, notifier), FakeJobs()
    w = ChannelWatcher(app, jobs, uploads=FakeUploads([vid(1, 2)]))
    for attempt in range(3):
        assert w.tick() == ["https://www.youtube.com/watch?v=v1"], attempt
        jobs.finish("failed")
    assert w.tick() == [] and len(jobs.started) == 3
    assert notifier.names().count("error") == 1                          # one message after the last try


def test_channel_clips_always_go_to_that_campaign(cfg, notifier):
    app = make_app(cfg, notifier)
    camps = app.pick_campaigns("CORE", {"campaigns": ["core-yt"]}, vod=True)
    assert [c["id"] for c in camps] == ["core-yt"]                     # channel name needn't be one of our streamers
    assert [c["id"] for c in app.campaigns.for_row({"streamer": "CORE", "platform": "vod",
                                                     "campaign": "core-yt"})] == ["core-yt"]
    jobs = FakeJobs()
    yt = FakeUploads([vid(1, 2)])
    yt.channel_title = "CORE"
    ChannelWatcher(app, jobs, uploads=yt).tick()
    args = jobs.started[0][2]
    assert args[1] == "CORE" and args[5] == "core-yt" and "CORE" in args[6]


def test_a_restart_never_clips_the_same_video_twice(cfg, notifier):
    app, jobs = make_app(cfg, notifier), FakeJobs()
    yt = FakeUploads([vid(1, 2)])
    assert ChannelWatcher(app, jobs, uploads=yt).tick()                 # job starts…
    app.db.start_session("CORE", "vod", "https://www.youtube.com/watch?v=v1", "Video 1", "VOD")
    fresh = FakeJobs()                                                  # …the clipper restarts, the job is gone
    assert ChannelWatcher(app, fresh, uploads=yt).tick() == [] and fresh.started == []
    assert "v1" in ChannelWatcher(app, fresh, uploads=yt).seen()[next(iter(ChannelWatcher(app, fresh, uploads=yt).seen()))]["done"]


def test_a_job_lost_before_it_started_is_tried_again(cfg, notifier):
    app, jobs = make_app(cfg, notifier), FakeJobs()
    yt = FakeUploads([vid(1, 2)])
    ChannelWatcher(app, jobs, uploads=yt).tick()
    fresh = FakeJobs()                                                  # restart before any session was made
    assert ChannelWatcher(app, fresh, uploads=yt).tick() == ["https://www.youtube.com/watch?v=v1"]
