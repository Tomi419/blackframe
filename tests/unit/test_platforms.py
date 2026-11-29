"""Stage 1: live detection parsers for Twitch, Kick and YouTube (HTTP faked)."""
import types

import pytest

import clipper.platforms.base as base
from clipper.platforms.kick import Kick
from clipper.platforms.twitch import Twitch
from clipper.platforms.youtube import YouTube


def resp(json=None, text="", status=200):
    return types.SimpleNamespace(json=lambda: json, text=text, status_code=status, ok=status < 400,
                                 raise_for_status=lambda: None if status < 400 else (_ for _ in ()).throw(
                                     RuntimeError(status)))


@pytest.fixture
def token(monkeypatch):
    calls = []
    monkeypatch.setattr(base.requests, "post",
                        lambda url, data=None, timeout=None: calls.append(url) or resp({"access_token": "T",
                                                                                         "expires_in": 3600}))
    return calls


def test_twitch_reports_live_streams_with_game(monkeypatch, token):
    import clipper.platforms.twitch as tw
    seen = {}

    def get(url, params=None, headers=None, timeout=None):
        seen.update(params=params, headers=headers)
        return resp({"data": [{"user_login": "KaiCenat", "type": "live", "title": "GTA 6 DAY 1",
                               "game_name": "Grand Theft Auto VI", "id": "s1", "viewer_count": 300000,
                               "thumbnail_url": "https://x/{width}x{height}.jpg"}]})
    monkeypatch.setattr(tw.requests, "get", get)
    live = Twitch("cid", "sec").check_many(["kaicenat"])
    i = live["kaicenat"]
    assert i.category == "Grand Theft Auto VI" and i.url == "https://www.twitch.tv/kaicenat"
    assert i.thumbnail == "https://x/640x360.jpg" and i.viewers == 300000
    assert ("user_login", "kaicenat") in seen["params"] and seen["headers"]["Authorization"] == "Bearer T"
    assert token == ["https://id.twitch.tv/oauth2/token"]


def test_twitch_offline_and_unconfigured():
    assert Twitch("", "").check_many(["kaicenat"]) == {}


def test_twitch_token_is_cached(monkeypatch, token):
    import clipper.platforms.twitch as tw
    monkeypatch.setattr(tw.requests, "get", lambda *a, **k: resp({"data": []}))
    t = Twitch("cid", "sec")
    t.check_many(["a"])
    t.check_many(["a"])
    assert len(token) == 1


def test_kick_live_and_offline(monkeypatch, token):
    import clipper.platforms.kick as kk
    state = {"live": True}
    monkeypatch.setattr(kk.requests, "get", lambda url, params=None, headers=None, timeout=None: resp(
        {"data": [{"broadcaster_user_id": 7, "stream_title": "GTA 6 w/ chat", "category": {"name": "Grand Theft Auto VI"},
                   "stream": {"is_live": state["live"], "viewer_count": 50000, "start_time": "2026-11-19T12:00:00Z"}}]}))
    k = Kick("cid", "sec")
    i = k.check("adinross")
    assert i.platform == "kick" and i.category == "Grand Theft Auto VI" and i.url == "https://kick.com/adinross"
    state["live"] = False
    assert k.check("adinross") is None
    assert token == ["https://id.kick.com/oauth/token"]


def test_kick_chatroom_falls_back_to_config(monkeypatch):
    import clipper.platforms.kick as kk
    monkeypatch.setattr(kk.requests, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cloudflare")))
    assert Kick("", "").chatroom_id("adinross", fallback=875062) == 875062


def test_youtube_resolves_handle_then_detects_live(monkeypatch):
    import clipper.platforms.youtube as yt
    page = {"html": "<html>offline</html>"}
    uploads = {"items": []}

    def get(url, params=None, headers=None, cookies=None, timeout=None):
        if url.endswith("/channels"):
            assert params["forHandle"] == "@IShowSpeed"
            return resp({"items": [{"id": "UCWsDFcIhY2DBi3GB5uykGXA"}]})
        if "/live" in url:
            assert cookies.get("SOCS")            # skips the UK/EU consent page
            return resp(text=page["html"])
        if url.endswith("/playlistItems"):
            assert params["playlistId"] == "UUWsDFcIhY2DBi3GB5uykGXA"
            return resp(uploads)
        return resp({"items": [{"id": "abcdefghijk",
                                "snippet": {"title": "SPEED PLAYS GTA 6", "thumbnails": {"high": {"url": "t"}}},
                                "liveStreamingDetails": {"actualStartTime": "x", "concurrentViewers": "90000",
                                                         "activeLiveChatId": "chat1"}}]})
    monkeypatch.setattr(yt.requests, "get", get)
    y = YouTube("key")
    assert y.check("@IShowSpeed") is None
    page["html"] = ('<link rel="canonical" href="https://www.youtube.com/watch?v=abcdefghijk">'
                    '"isLiveNow":true')
    i = y.check("@IShowSpeed")
    assert i.stream_id == "abcdefghijk" and i.extra["live_chat_id"] == "chat1" and i.viewers == 90000


def test_youtube_api_fallback_finds_a_live_stream_the_probe_missed(monkeypatch):
    import clipper.platforms.youtube as yt
    calls = []

    def get(url, params=None, headers=None, cookies=None, timeout=None):
        calls.append(url.rsplit("/", 1)[-1])
        if url.endswith("/channels"):
            return resp({"items": [{"id": "UCWsDFcIhY2DBi3GB5uykGXA"}]})
        if "/live" in url:
            return resp(text="<html>consent page</html>")      # probe sees nothing
        if url.endswith("/playlistItems"):
            return resp({"items": [{"contentDetails": {"videoId": "old00000000"}},
                                   {"contentDetails": {"videoId": "live0000000"}}]})
        ids = params["id"].split(",")
        items = [{"id": "old00000000", "liveStreamingDetails": {"actualStartTime": "a", "actualEndTime": "b"}},
                 {"id": "live0000000", "snippet": {"title": "52 HOUR GTA 6", "thumbnails": {}},
                  "liveStreamingDetails": {"actualStartTime": "a", "activeLiveChatId": "c"}}]
        return resp({"items": [it for it in items if it["id"] in ids]})
    monkeypatch.setattr(yt.requests, "get", get)
    y = YouTube("key")
    i = y.check("@IShowSpeed")
    assert i and i.stream_id == "live0000000" and i.title == "52 HOUR GTA 6"
    n = calls.count("playlistItems")
    for _ in range(3):                            # within 5 minutes: the API answer is reused, no extra quota,
        assert y.check("@IShowSpeed").stream_id == "live0000000"   # and the session isn't dropped as offline
    assert calls.count("playlistItems") == n


def test_kick_chat_key_is_looked_up_with_fallback(monkeypatch):
    import clipper.platforms.kick as kk
    monkeypatch.setattr(kk.requests, "post", lambda *a, **k: resp(
        {"data": {"provider": "pusher", "pusher": {"key": "abcdef0123456789abcd", "cluster": "eu1"}}}))
    assert kk.resolve_pusher() == ("abcdef0123456789abcd", "eu1")
    monkeypatch.setattr(kk.requests, "post", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert kk.resolve_pusher() == ("34bf7a0ff419a2a775b9", "us2")
    assert "32cbd69e4b950bf97679" not in kk.PUSHER_URL
