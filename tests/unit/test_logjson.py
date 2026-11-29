"""Structured JSON log: one parseable object per line, extra fields kept, secrets masked."""
import json
import logging

from clipper.logjson import json_handler, mask


def _logger(tmp_path):
    log = logging.getLogger("test-json")
    log.handlers, log.propagate = [], False
    log.setLevel(logging.INFO)
    log.addHandler(json_handler(tmp_path / "c.jsonl"))
    return log, tmp_path / "c.jsonl"


def test_each_record_is_one_json_line_with_extra_fields(tmp_path):
    log, path = _logger(tmp_path)
    log.info("clip %s posted", 12, extra={"event": "posted", "clip_id": 12, "platform": "youtube"})
    log.warning("slow segment")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert rows[0]["msg"] == "clip 12 posted" and rows[0]["level"] == "INFO" and rows[0]["logger"] == "test-json"
    assert rows[0]["event"] == "posted" and rows[0]["clip_id"] == 12 and rows[0]["platform"] == "youtube"
    assert rows[1]["level"] == "WARNING" and rows[0]["ts"].endswith("+00:00")


def test_tracebacks_are_kept(tmp_path):
    log, path = _logger(tmp_path)
    try:
        raise ValueError("bad JSON from the judge")
    except ValueError:
        log.exception("judge failed")
    row = json.loads(path.read_text().splitlines()[0])
    assert "ValueError: bad JSON from the judge" in row["exc"]


def test_secrets_never_reach_the_log(tmp_path):
    log, path = _logger(tmp_path)
    log.error("call failed with key sk-ant-api03-ABCDEFGHIJKLMNOP and access_token=xyz123secret")
    text = path.read_text()
    assert "ABCDEFGHIJKLMNOP" not in text and "xyz123secret" not in text and "<hidden>" in text
    assert mask("nothing secret here") == "nothing secret here"
