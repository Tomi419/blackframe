"""Structured logging: every log record also goes to logs/clipper.jsonl as one JSON object per line.

The text log (logs/clipper.log) stays for reading by eye; the JSON log is for searching and counting:
which component warns most, how often a platform fails, how long analysis takes. Fields:
ts (ISO 8601, UTC), level, logger, msg, plus exc (traceback text) when there is one and any extra
fields passed as `log.info(..., extra={"event": "post_failed", "clip_id": 12, "platform": "youtube"})`.
Secrets never reach it: values that look like API keys or tokens are masked before writing.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re

# attributes every LogRecord has; anything else on a record came from `extra=` and is kept
_STANDARD = set(vars(logging.LogRecord("x", 0, "x", 0, "x", None, None))) | {"message", "asctime"}
_SECRET = re.compile(r"(sk-ant-[\w-]{6})[\w-]+|((?:access_token|api_key|token|secret)[\"']?\s*[:=]\s*[\"']?)[^\s\"',&]+",
                     re.IGNORECASE)


def mask(text: str) -> str:
    return _SECRET.sub(lambda m: (m.group(1) or m.group(2)) + "<hidden>", text)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": dt.datetime.fromtimestamp(record.created, dt.timezone.utc).isoformat(timespec="milliseconds"),
               "level": record.levelname, "logger": record.name, "msg": mask(record.getMessage())}
        if record.exc_info:
            out["exc"] = mask(self.formatException(record.exc_info))
        for k, v in vars(record).items():
            if k not in _STANDARD and not k.startswith("_"):
                out[k] = v if isinstance(v, (int, float, bool, type(None))) else mask(str(v))
        return json.dumps(out, ensure_ascii=False)


def json_handler(path, max_bytes: int = 20_000_000, backups: int = 5) -> logging.Handler:
    from logging.handlers import RotatingFileHandler
    h = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    h.setFormatter(JsonFormatter())
    return h
