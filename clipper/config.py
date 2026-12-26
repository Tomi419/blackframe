"""Loads config.yaml + .env + dashboard overrides (data/settings.json) into one object."""
from __future__ import annotations

import copy
import json
import os
import re
import threading
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


# Settings the dashboard may change: dotted path → (type, allowed values or (min, max))
SETTINGS = {
    "brand.about": (str, None),
    "posting.mode": (str, ("review", "auto")),
    "posting.slots": ("times", None),
    "posting.label_ai": (bool, None),
    "posting.default_hashtags": (str, None),
    "posting.min_minutes_between_posts": (int, (0, 600)),
    "posting.youtube_max_uploads_per_day": (int, (1, 100)),
    "posting.platform_daily_limits.tiktok": (int, (1, 100)),
    "posting.platform_daily_limits.instagram": (int, (1, 100)),
    "posting.platform_daily_limits.x": (int, (1, 100)),
    "posting.x_max_seconds": (int, (10, 14400)),
    "analysis.max_clips_per_segment": (int, (1, 5)),
    "analysis.pre_roll_s": (int, (0, 60)),
    "analysis.llm.min_score": (int, (0, 100)),
    "analysis.llm.enabled": (bool, None),
    "analysis.llm.daily_budget_usd": (float, (0, 100)),
    "render.watermark": (str, None),
}
# Keys the dashboard may replace in .env. It can never read them back.
KEYS = ("POST_FOR_ME_API_KEY", "ANTHROPIC_API_KEY")


class SettingsError(ValueError):
    pass


def parse_times(v) -> list[str]:
    """"18:30, 9:05" → ["09:05", "18:30"]"""
    items = v if isinstance(v, list) else re.split(r"[\s,]+", str(v))
    out = set()
    for t in (str(x).strip() for x in items):
        if not t:
            continue
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", t)
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise SettingsError(f"{t} isn't a time like 18:30")
        out.add(f"{int(m.group(1)):02d}:{m.group(2)}")
    if not out:
        raise SettingsError("keep at least one posting time")
    return sorted(out)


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
        for sub in ("clips", "previews", "work", "jobs", "inbox"):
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
        self.raw = raw

    @property
    def library(self) -> Path:
        """Your photos and videos. Anything dropped in this folder shows up in the dashboard."""
        return self.data_dir / "inbox"

    def update_settings(self, changes: dict) -> dict:
        """Validate + persist dashboard changes; returns the effective settings."""
        with self._lock:
            ov = self.overrides()
            for k, v in changes.items():
                if k not in SETTINGS:
                    raise SettingsError(f"unknown setting {k}")
                typ, rule = SETTINGS[k]
                if typ == "times":
                    ov[k] = parse_times(v)
                    continue
                try:
                    v = (v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")) \
                        if typ is bool else typ(v)
                except (TypeError, ValueError):
                    raise SettingsError(f"{k} must be {typ.__name__}")
                if isinstance(rule, tuple) and typ is str and v not in rule:
                    raise SettingsError(f"{k} must be one of {', '.join(rule)}")
                if isinstance(rule, tuple) and typ in (int, float) and not rule[0] <= v <= rule[1]:
                    raise SettingsError(f"{k} must be between {rule[0]} and {rule[1]}")
                ov[k] = v
            tmp = self.settings_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(ov, indent=2))
            tmp.replace(self.settings_path)
            self._rebuild()
        return self.effective_settings()

    def effective_settings(self) -> dict:
        return {k: _get(self.raw, k) for k in SETTINGS}

    def set_key(self, name: str, value: str, env_path: Path | None = None):
        """Replace one key in .env (kept private to this user) and use it straight away."""
        value = value.strip()
        if name not in KEYS:
            raise SettingsError("that key can't be changed here")
        if not re.fullmatch(r"[\w.\-]{8,400}", value):
            raise SettingsError("that doesn't look like an API key: paste the key on its own")
        path = env_path or ROOT / ".env"
        with self._lock:
            lines = path.read_text().splitlines() if path.exists() else []
            hit = False
            for i, line in enumerate(lines):
                if line.startswith(f"{name}="):
                    lines[i], hit = f"{name}={value}", True
            if not hit:
                lines.append(f"{name}={value}")
            tmp = path.with_name(path.name + ".tmp")
            tmp.touch(mode=0o600)
            tmp.write_text("\n".join(lines) + "\n")
            tmp.replace(path)
            os.environ[name] = value

    def __getitem__(self, k):
        return self.raw[k]

    @staticmethod
    def env(name: str, default: str = "") -> str:
        return os.getenv(name, default).strip()
