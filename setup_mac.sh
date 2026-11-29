#!/usr/bin/env bash
# One-time setup for Apple Silicon Macs (tested target: MacBook Pro M4 Pro).
# Run from Terminal:   bash ~/Documents/gta6-clipper/setup_mac.sh
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/gta6-clipper"
say() { printf "\n\033[1;32m▶ %s\033[0m\n" "$*"; }

[[ "$(uname -s)" == "Darwin" && "$(uname -m)" == "arm64" ]] || { echo "This script is for Apple Silicon Macs."; exit 1; }

# 1. Live outside ~/Documents: background (launchd) jobs get blocked by macOS privacy prompts there.
if [[ "$SRC" != "$DEST" ]]; then
  say "Installing to $DEST"
  mkdir -p "$DEST"
  rsync -a --exclude ".venv" --exclude "data" --exclude "logs" --exclude "*-output.txt" "$SRC/" "$DEST/"
  chmod 600 "$DEST/.env"
fi
cd "$DEST"

# 2. Homebrew + system tools
if ! command -v brew >/dev/null 2>&1; then
  say "Installing Homebrew (asks for your Mac password)"
  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  eval "$(/opt/homebrew/bin/brew shellenv)"
fi
eval "$(/opt/homebrew/bin/brew shellenv)"
say "Installing Python 3.12, ffmpeg and the caption font"
brew install python@3.12 ffmpeg deno
brew install --cask font-montserrat || true

# 3. Python environment
say "Creating Python environment"
PY="$(brew --prefix python@3.12)/bin/python3.12"
[[ -d .venv ]] || "$PY" -m venv .venv
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -r requirements.txt -q

# 4. Download the speech model once (~1.6 GB) so the first stream isn't slow
say "Downloading Whisper large-v3-turbo for the Apple GPU (one-off, ~1.6 GB)"
.venv/bin/python - <<'PY'
import numpy as np, mlx_whisper
mlx_whisper.transcribe(np.zeros(16000 * 2, dtype=np.float32),
                       path_or_hf_repo="mlx-community/whisper-large-v3-turbo", verbose=None)
print("model ready")
PY

chmod +x clipperctl
mkdir -p logs data

# 4b. A "GTA6 Clipper" app in ~/Applications that opens the dashboard (Launchpad / Spotlight / Dock)
mkdir -p "$HOME/Applications"
osacompile -o "$HOME/Applications/GTA6 Clipper.app" -e 'open location "http://localhost:8787"' 2>/dev/null || true

# 5. Verify every key and account (a copy of the result is saved next to the setup files)
say "Checking keys, accounts and Discord"
.venv/bin/python -m clipper check 2>&1 | tee "$SRC/check-output.txt" || true

cat <<'EOF'

────────────────────────────────────────────────────────────
 Setup done. Next:
   1. Fix any ❌ above (Kick + YouTube keys go in ~/gta6-clipper/.env)
   2. Dry run on any GTA/stream video:
        cd ~/gta6-clipper && ./clipperctl test ~/Movies/some_vod.mp4 "Kai Cenat"
   3. Start it 24/7 (auto-starts at login, restarts if it crashes), opens the dashboard:
        ./clipperctl install
      Dashboard any time: the "GTA6 Clipper" app (Spotlight), or http://localhost:8787
   4. Keep the Mac awake: see README §3 (plugged in, sleep settings)
────────────────────────────────────────────────────────────
EOF
