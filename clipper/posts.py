"""What a post is: its media, which platforms can take it, and the exact text each platform gets."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

PLATFORMS = ("tiktok", "instagram", "youtube", "x")
NAMES = {"tiktok": "TikTok", "instagram": "Instagram", "youtube": "YouTube", "x": "X"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
MEDIA_EXT = VIDEO_EXT | IMAGE_EXT

# Hashtags each platform rewards: Instagram allows at most 5 per post, YouTube shows the first 3 above the
# title, TikTok search reads the caption itself, X readers skip tag walls.
TAG_LIMITS = {"instagram": 5, "tiktok": 5, "youtube": 3, "x": 2}
CAPTION_LIMITS = {"tiktok": 2200, "instagram": 2200, "youtube": 5000, "x": 280}
TAG = re.compile(r"(?<![\w&])#\w+")


def _load(v, default):
    if v is None or v == "":
        return default
    if isinstance(v, (list, dict)):
        return v
    try:
        return json.loads(v)
    except ValueError:
        return default


def options_of(clip: dict) -> dict:
    return _load(clip.get("options"), {})


def platforms_of(clip: dict) -> list[str]:
    """The platforms this post is for (rows from before the hub went to all of them)."""
    return _load(clip.get("platforms"), None) or list(PLATFORMS)


def media_of(clip: dict) -> list[dict]:
    """[{file, kind, duration…}]; clips made from a long video have just their one file."""
    m = _load(clip.get("media"), None)
    if m is not None:
        return m
    if not clip.get("file"):
        return []
    return [{"file": clip["file"], "kind": "video", "duration": clip.get("duration") or 0}]


def media_missing(clip: dict) -> bool:
    return any(not Path(m["file"]).is_file() for m in media_of(clip))


def describe_media(path: Path) -> dict:
    """Kind, size and length of one photo or video. Raises ValueError with a readable reason."""
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"{path.name} is no longer in the library")
    if path.suffix.lower() in IMAGE_EXT:
        from PIL import Image
        try:
            with Image.open(path) as im:
                w, h = im.size
        except Exception:
            raise ValueError(f"{path.name} isn't a readable image")
        return {"file": str(path), "kind": "image", "duration": 0, "width": w, "height": h}
    if path.suffix.lower() in VIDEO_EXT:
        from .render import probe
        try:
            info = probe(path)
        except (subprocess.CalledProcessError, ValueError):
            info = {}
        if not info.get("duration") or not info.get("width"):
            raise ValueError(f"{path.name} isn't a readable video")
        return {"file": str(path), "kind": "video", **info}
    raise ValueError(f"{path.name}: use an mp4, mov, webm or mkv video, or a jpg, png or webp image")


def problem(plat: str, media: list[dict], text: str = "", x_max: float = 140, story: bool = False) -> str:
    """Why this platform can't take this post, or "" when it can."""
    videos = [m for m in media if m["kind"] == "video"]
    images = [m for m in media if m["kind"] == "image"]
    longest = max((m.get("duration") or 0 for m in videos), default=0)
    if plat == "youtube":
        return "" if len(videos) == 1 and not images else "YouTube takes one video per post"
    if plat == "tiktok":
        if not media:
            return "TikTok needs a video or photos"
        if videos and (images or len(videos) > 1):
            return "TikTok takes one video, or photos, not a mix"
        if len(images) > 35:
            return "TikTok takes up to 35 photos"
        return "TikTok takes videos up to 10 minutes" if longest > 600 else ""
    if plat == "instagram":
        if not media:
            return "Instagram needs a photo or video"
        if len(media) > 10:
            return "Instagram takes up to 10 photos or videos"
        if story and longest > 60:
            return "Instagram Stories take videos up to 60 seconds"
        return "Instagram takes videos up to 15 minutes" if longest > 900 else ""
    if plat == "x":
        if not media and not text.strip():
            return "Write something or add media"
        if videos and (images or len(videos) > 1):
            return "X takes one video, or up to 4 photos"
        if len(images) > 4:
            return "X takes up to 4 photos"
        if longest > x_max:
            return f"X takes videos up to {int(x_max)} seconds on this account"
        return ""
    return "Unknown platform"


def split_tags(v) -> list[str]:
    """"food, #Travel" → ["#food", "#Travel"], no repeats."""
    items = v if isinstance(v, list) else re.split(r"[\s,]+", str(v or ""))
    out, seen = [], set()
    for t in items:
        t = re.sub(r"[^\w]", "", str(t))
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append("#" + t)
    return out


def x_text(text: str, limit: int = 280) -> str:
    """X allows 280 characters: keep the caption, then add whole hashtags while they fit."""
    head, _, tags = text.partition("\n\n#")
    tags = "#" + tags if tags else ""
    if len(head) > limit:
        return head[:limit - 1].rstrip() + "…"
    out, sep = head, "\n\n"
    for t in tags.split():
        if len(out) + len(sep) + len(t) > limit:
            break
        out, sep = out + sep + t, " "
    return out.strip()


def title_of(clip: dict) -> str:
    """The YouTube title: the one given, else the headline, else the caption's first line."""
    first = (clip.get("caption") or "").strip().split("\n")[0]
    t = clip.get("yt_title") or clip.get("hook") or first or "Untitled"
    return (re.sub(r"\s+", " ", re.sub(r"[<>]", "", TAG.sub("", t))).strip() or "Untitled")[:95]


def caption_for(plat: str, clip: dict, default_tags: str = "") -> str:
    """Exactly what gets posted on this platform. A caption written just for it is used as it is."""
    opts = options_of(clip)
    own = (opts.get("captions") or {}).get(plat, "").strip()
    limit = CAPTION_LIMITS.get(plat, 2200)
    if own:
        text = own
    else:
        text = (clip.get("caption") or "").strip()
        in_text = {t.lower() for t in TAG.findall(text)}
        room = max(0, TAG_LIMITS.get(plat, 5) - len(in_text))
        tags = [t for t in split_tags(split_tags(_load(clip.get("hashtags"), [])) + split_tags(default_tags))
                if t.lower() not in in_text][:room]
        if tags:
            text = f"{text}\n\n{' '.join(tags)}".strip()
    if opts.get("paid") and not re.search(r"(?<!\w)#ad\b", text, re.I):
        text = f"#ad {text}".strip()             # paid posts have to say so wherever they run
    return x_text(text, limit) if plat == "x" else text[:limit]


def account_config(plat: str, clip: dict, base: dict, default_tags: str = "") -> dict:
    """Post for Me's per-account settings for this post."""
    c, opts, media = dict(base or {}), options_of(clip), media_of(clip)
    c["caption"] = caption_for(plat, clip, default_tags)
    video = any(m["kind"] == "video" for m in media)
    if plat == "youtube":
        c["title"] = title_of(clip)
        if opts.get("ai"):
            c["contains_synthetic_media"] = True
    elif plat == "tiktok":
        if opts.get("ai"):
            c["is_ai_generated"] = True
        if opts.get("paid"):
            c["disclose_branded_content"] = True
        if not video:
            c.pop("allow_duet", None)
            c.pop("allow_stitch", None)
    elif plat == "instagram":
        c["placement"] = "stories" if opts.get("story") else "reels" if video and len(media) == 1 else "timeline"
        if c["placement"] != "reels":
            c.pop("share_to_feed", None)
    return c
