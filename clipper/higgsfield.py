"""Higgsfield makes the AI clips and pictures. This drives its official command line tool, which spends the
credits of the plan you already have, so there is no extra API key or bill.

Making something always goes: quote (free) → you approve the credits → create → wait → download. A job's id is
saved the moment it exists, so a restart picks it up again instead of paying twice.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

import requests

from .config import KEYS, ROOT

log = logging.getLogger("higgsfield")
UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)
FAILED = {"failed", "error", "nsfw", "ip_detected", "canceled", "cancelled", "rejected"}
WHY = {"nsfw": "Higgsfield's content check refused it: reword the description",
       "ip_detected": "Higgsfield's copyright check refused it: describe something original instead"}


TOOL = ROOT / "data" / "tools" / "higgsfield"          # where install() puts it
PACKAGE = "https://registry.npmjs.org/@higgsfield/cli/latest"
RELEASE = "https://github.com/higgsfield-ai/cli/releases/download"


class HiggsfieldError(ValueError):
    """`need` is what fixes it: install | signin | workspace | "" (nothing in the app can)."""

    def __init__(self, text: str, need: str = ""):
        super().__init__(text)
        self.need = need


def dig(obj, *keys):
    """The first non-empty value under any of `keys`, looking at the outer levels first."""
    level = [obj]
    while level:
        for key in keys:
            for o in level:
                if isinstance(o, dict) and o.get(key) not in (None, "", [], {}):
                    return o[key]
        level = [v for o in level for v in (o.values() if isinstance(o, dict) else o if isinstance(o, list) else ())]
    return None


def number(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _flag(v) -> str:
    return str(v).lower() if isinstance(v, bool) else str(v)


def clean_env() -> dict:
    """Blackframe's own keys are none of the tool's business."""
    return {**{k: v for k, v in os.environ.items() if k not in KEYS and k != "DISCORD_BOT_TOKEN"},
            "HIGGSFIELD_DISABLE_TELEMETRY": "1"}


def _get(url: str) -> bytes:
    r = requests.get(url, timeout=120)
    r.raise_for_status()
    return r.content


def _only(tgz: bytes, name: str) -> bytes:
    """One named file out of an archive. Nothing else in it is ever written to disk."""
    with tarfile.open(fileobj=io.BytesIO(tgz), mode="r:gz") as t:
        for m in t:
            if m.isfile() and m.name == name:
                return t.extractfile(m).read()
    raise RuntimeError(f"{name} is missing from Higgsfield's download")


def install() -> str:
    """Higgsfield's official ready-made program, the same file its npm package installs. Needs no Homebrew, npm or
    Apple Command Line Tools. The npm registry vouches for the package, whose checksums vouch for the program."""
    system = {"Darwin": "darwin", "Linux": "linux"}.get(platform.system())
    cpu = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64"}.get(platform.machine())
    if not system or not cpu:
        raise RuntimeError("Higgsfield has no version of its tool for this computer")
    try:
        meta = json.loads(_get(PACKAGE))
        version, dist = str(meta["version"]), meta["dist"]
        if not re.fullmatch(r"[\w.+-]+", version) or not dist["tarball"].startswith("https://registry.npmjs.org/"):
            raise RuntimeError("the npm registry gave an answer that doesn't look right")
        package = _get(dist["tarball"])
        if "sha512-" + base64.b64encode(hashlib.sha512(package).digest()).decode() not in dist["integrity"].split():
            raise RuntimeError("the download didn't match its checksum, so it wasn't installed")
        name = f"hf_{version}_{system}_{cpu}.tar.gz"
        want = json.loads(_only(package, "package/checksums.json"))["archives"][name]
        archive = _get(f"{RELEASE}/v{version}/{name}")
    except requests.RequestException as e:
        raise RuntimeError(f"couldn't download it, check the internet connection and try again ({e})") from e
    except (KeyError, ValueError, AttributeError) as e:
        raise RuntimeError("Higgsfield has changed how its tool is published, so Blackframe needs an update") from e
    if hashlib.sha256(archive).hexdigest() != want.lower():
        raise RuntimeError("the download didn't match its checksum, so it wasn't installed")
    TOOL.parent.mkdir(parents=True, exist_ok=True)
    tmp = TOOL.with_name("higgsfield.new")
    tmp.write_bytes(_only(archive, "hf"))
    tmp.chmod(0o755)
    try:
        r = subprocess.run([str(tmp), "--help"], capture_output=True, text=True, timeout=60, env=clean_env(),
                           stdin=subprocess.DEVNULL)
    except OSError as e:
        tmp.unlink()
        raise RuntimeError(f"it downloaded but won't start on this Mac ({e})") from e
    if r.returncode:
        tmp.unlink()
        raise RuntimeError(f"it downloaded but won't start on this Mac: {(r.stderr or r.stdout).strip()[-200:]}")
    tmp.replace(TOOL)
    return version


class Higgsfield:
    def __init__(self):
        self._status, self._status_at = None, 0.0
        self._quotes: dict = {}

    def path(self) -> str | None:
        return shutil.which("higgsfield") or (str(TOOL) if TOOL.is_file() else None)

    def call(self, *args: str, timeout: float = 60):
        """Run one command and return its JSON."""
        exe = self.path()
        if not exe:
            raise HiggsfieldError("Higgsfield's tool isn't installed yet", "install")
        r = subprocess.run([exe, *args, "--json", "--no-color"], capture_output=True, text=True, timeout=timeout,
                           env=clean_env(), stdin=subprocess.DEVNULL)
        if r.returncode:
            text = (r.stderr or r.stdout).strip()
            low = text.lower()
            if "no workspace" in low:
                raise HiggsfieldError("Pick which Higgsfield workspace pays for this", "workspace")
            if any(s in low for s in ("not authenticated", "session expired", "auth login", "stored credentials")):
                raise HiggsfieldError("Sign in to Higgsfield first", "signin")
            log.warning("higgsfield %s failed: %s", " ".join(args[:2]), text[:500])
            first = next((re.sub(r"^error:\s*", "", x, flags=re.I) for x in text.splitlines() if x.strip()), "")
            raise HiggsfieldError(f"Higgsfield: {first[:300] or 'something went wrong'}")
        try:
            return json.loads(r.stdout)
        except ValueError:
            raise HiggsfieldError("Higgsfield's answer couldn't be read")

    # ── account ──
    def status(self, fresh: bool = False) -> dict:
        """{need, credits, workspaces, models, error}. Kept for a minute: each check is a call to Higgsfield."""
        if not fresh and self._status and time.time() - self._status_at < 60:
            return self._status
        s = {"need": "", "credits": None, "workspaces": [], "models": None, "error": ""}
        try:
            try:
                acc = self.call("account", "status")
            except HiggsfieldError as e:
                if e.need != "workspace":
                    raise
                s["workspaces"] = self.workspaces()          # says so when the real problem is the sign-in
                if len(s["workspaces"]) != 1:
                    raise
                self.pick_workspace(s["workspaces"][0]["id"])
                acc = self.call("account", "status")
            s["credits"] = number(dig(acc, "credits_exact", "credits", "available_credits", "balance"))
            try:
                s["models"] = json.dumps(self.call("model", "list"))
            except (HiggsfieldError, subprocess.TimeoutExpired):
                pass                                        # only used to hide models the account can't use
        except HiggsfieldError as e:
            s.update(need=e.need, error=str(e))
        except subprocess.TimeoutExpired:
            s["error"] = "Higgsfield isn't answering. Try again in a minute."
        self._status, self._status_at = s, time.time()
        return s

    def workspaces(self) -> list[dict]:
        data = self.call("workspace", "list")
        items = data if isinstance(data, list) else next((v for v in data.values() if isinstance(v, list)), []) \
            if isinstance(data, dict) else []
        return [{"id": str(w.get("id") or w.get("workspace_id")), "name": str(w.get("name") or "Workspace")[:80],
                 "credits": number(dig(w, "credits_exact", "credits"))}
                for w in items if isinstance(w, dict) and (w.get("id") or w.get("workspace_id"))]

    def pick_workspace(self, wid: str):
        if not UUID.fullmatch(wid):
            raise HiggsfieldError("unknown workspace")
        exe = self.path()
        r = subprocess.run([exe, "workspace", "set", wid], capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
        if r.returncode:
            raise HiggsfieldError(f"Higgsfield: {(r.stderr or r.stdout).strip()[:200]}")
        self._status = None

    # ── making things ──
    @staticmethod
    def args(model: dict, prompt: str, seconds: int | None, image: str = "") -> list[str]:
        opts = {"aspect_ratio": "9:16", **(model.get("args") or {}), **((model.get("image_args") or {}) if image else {})}
        # a value starting with @ means "read this file" to the tool, and one starting with - is a flag
        out = [model["id"], "--prompt", re.sub(r"\s+", " ", prompt).strip().lstrip("@- ") or "scene"]
        for k, v in opts.items():
            out += [f"--{k}", _flag(v)]
        if seconds:
            out += ["--duration", str(int(seconds))]
        if image:
            out += ["--start-image", image]
        return out

    def quote(self, model: dict, seconds: int | None, image: str = "") -> float:
        """Credits for one clip or picture. Free, and the wording doesn't change the price."""
        key = (json.dumps(model, sort_keys=True), seconds, bool(image))
        hit = self._quotes.get(key)
        if hit and time.time() - hit[1] < 600:
            return hit[0]
        got = self.call("generate", "cost", *self.args(model, "a calm sea at dawn", seconds, image), timeout=180)
        credits = number(dig(got, "credits_exact", "credits", "cost"))
        if credits is None:
            raise HiggsfieldError("Higgsfield didn't say what this costs, so nothing was made")
        self._quotes[key] = (credits, time.time())
        return credits

    def create(self, model: dict, prompt: str, seconds: int | None, image: str = "") -> str:
        """Start one job (this spends credits) and return its id."""
        try:
            got = self.call("generate", "create", *self.args(model, prompt, seconds, image), timeout=300)
        except subprocess.TimeoutExpired:
            raise HiggsfieldError("Higgsfield didn't confirm in time. Look on higgsfield.ai before trying again: "
                                  "it may have started, and trying again would pay twice.")
        finally:
            self._status = None                             # the balance has changed
        if isinstance(got, dict) and isinstance(got.get("jobs"), list):
            got = got["jobs"]
        while isinstance(got, list) and got:
            got = got[0]
        jid = got if isinstance(got, str) else dig(got, "job_id", "id")
        if not jid or not UUID.fullmatch(str(jid)):
            raise HiggsfieldError("Higgsfield started this but gave no job number. Find it on higgsfield.ai and import "
                                  "it, rather than paying again.")
        return str(jid)

    def result(self, jid: str) -> tuple[str, str]:
        """(state, detail): ("done", link) · ("failed", why) · ("working", "")"""
        got = self.call("generate", "get", jid)
        state = str(dig(got, "status", "job_status") or "").lower()
        if state in FAILED:
            return "failed", WHY.get(state, "Higgsfield couldn't make this one: reword the description and try again")
        url = dig(got, "result_url") or dig(got, "url")
        if state in ("completed", "done", "success", "succeeded") and isinstance(url, str) and url.startswith("https://"):
            return "done", url
        return "working", ""
