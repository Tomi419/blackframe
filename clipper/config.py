"""Loads config.yaml + .env + dashboard overrides (data/settings.json) into one object."""
from __future__ import annotations

import copy
import json
import os
import threading
from dataclasses import dataclass, field, fields
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Streamer:
    name: str
    twitch: str = ""
    kick: str = ""
    youtube: str = ""
    hashtags: list = field(default_factory=list)
    layout: str = "auto"
    facecam: list | None = None
    kick_chatroom_id: int | None = None   # only if auto-lookup is blocked by Cloudflare
    enabled: bool = True

    @property
    def key(self) -> str:
        return self.name.lower().replace(" ", "")


# Settings the dashboard may change: dotted path → (type, allowed values or (min, max))
SETTINGS = {
    "posting.mode": (str, ("review", "auto")),
    "posting.max_posts_per_day_per_account": (int, (1, 50)),
    "posting.gta_ignores_daily_cap": (bool, None),
    "posting.youtube_max_uploads_per_day": (int, (1, 100)),
    "posting.platform_daily_limits.tiktok": (int, (1, 100)),
    "posting.platform_daily_limits.instagram": (int, (1, 100)),
    "posting.platform_daily_limits.x": (int, (1, 100)),
    "posting.min_minutes_between_posts": (int, (0, 600)),
    "posting.campaign_min_minutes_between_posts": (int, (0, 600)),
    "posting.drop_if_older_than_hours": (int, (1, 168)),
    "analysis.max_clips_per_segment": (int, (1, 5)),
    "analysis.pre_roll_s": (int, (0, 60)),
    "analysis.llm.min_score": (int, (0, 100)),
    "analysis.llm.enabled": (bool, None),
    "analysis.llm.daily_budget_usd": (float, (0, 100)),
    "game_filter.enabled": (bool, None),
    "monitor.poll_seconds": (int, (20, 600)),
    "render.watermark": (str, None),
}


class SettingsError(ValueError):
    pass


def _set(d: dict, dotted: str, value):
    parts = dotted.split(".")
    for p in parts[:-1]:
        d = d.setdefault(p, {})
    d[parts[-1]] = value


def _get(d: dict, dotted: str, default=None):
    for p in dotted.split("."):
        if not isinstance(d, dict) or p not in d:
            return default
        d = d[p]
    return d


class Config:
    def __init__(self, path: str | Path = ROOT / "config.yaml", data_dir: str | Path | None = None,
                 load_env: bool = True):
        if load_env:
            load_dotenv(ROOT / ".env")
        with open(path, "r", encoding="utf-8") as f:
            self.base = yaml.safe_load(f)
        self.data_dir = Path(data_dir).resolve() if data_dir else (ROOT / self.base["paths"]["data_dir"]).resolve()
        for sub in ("segments", "clips", "previews", "work", "jobs"):
            (self.data_dir / sub).mkdir(parents=True, exist_ok=True)
        self.settings_path = self.data_dir / "settings.json"
        self._lock = threading.Lock()
        self._rebuild()
        self.reload_if_changed()

    # ── overrides ──
    def reload_if_changed(self) -> bool:
        """Pick up data/settings.json edited outside the dashboard, without a restart."""
        try:
            m = self.settings_path.stat().st_mtime
        except OSError:
            m = 0
        if m == getattr(self, "_settings_mtime", None):
            return False
        first = not hasattr(self, "_settings_mtime")
        self._settings_mtime = m
        if first:
            return False
        with self._lock:
            self._rebuild()
        return True

    def overrides(self) -> dict:
        try:
            return json.loads(self.settings_path.read_text())
        except Exception:
            return {}

    def _rebuild(self):
        raw = copy.deepcopy(self.base)
        ov = self.overrides()
        for k, v in ov.items():
            if k in SETTINGS:
                _set(raw, k, v)
        enabled = ov.get("streamers.enabled", {})
        for s in raw["streamers"]:
            if s["name"] in enabled:
                s["enabled"] = bool(enabled[s["name"]])
        valid = {f.name for f in fields(Streamer)}
        self.raw = raw
        self.streamers = [Streamer(**{k: v for k, v in s.items() if k in valid}) for s in raw["streamers"]]

    def update_settings(self, changes: dict) -> dict:
        """Validate + persist dashboard changes; returns the effective settings."""
        with self._lock:
            ov = self.overrides()
            for k, v in changes.items():
                if k == "streamers.enabled":
                    names = {s["name"] for s in self.base["streamers"]}
                    if not isinstance(v, dict) or not set(v) <= names:
                        raise SettingsError("streamers.enabled must map streamer names to true/false")
                    ov.setdefault(k, {}).update({n: bool(b) for n, b in v.items()})
                    continue
                if k not in SETTINGS:
                    raise SettingsError(f"unknown setting {k}")
                typ, rule = SETTINGS[k]
                try:
                    v = (v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")) \
                        if typ is bool else typ(v)
                except (TypeError, ValueError):
                    raise SettingsError(f"{k} must be {typ.__name__}")
                if isinstance(rule, tuple) and typ is str and v not in rule:
                    raise SettingsError(f"{k} must be one of {', '.join(rule)}")
                if isinstance(rule, tuple) and typ is int and not rule[0] <= v <= rule[1]:
                    raise SettingsError(f"{k} must be between {rule[0]} and {rule[1]}")
                ov[k] = v
            tmp = self.settings_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(ov, indent=2))
            tmp.replace(self.settings_path)
            self._rebuild()
        return self.effective_settings()

    def effective_settings(self) -> dict:
        out = {k: _get(self.raw, k) for k in SETTINGS}
        out["streamers.enabled"] = {s.name: s.enabled for s in self.streamers}
        return out

    def __getitem__(self, k):
        return self.raw[k]

    @staticmethod
    def env(name: str, default: str = "") -> str:
        return os.getenv(name, default).strip()
