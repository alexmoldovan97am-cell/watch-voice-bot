#!/usr/bin/env bash
# Installs the watch-voice-bot server on a fresh Debian/Ubuntu VPS.
# Usage: bash install.sh
set -euo pipefail
unset PYTHONPATH PYTHONHOME   # keep pip from "finding" packages outside the venv
cd "$(dirname "$0")/server"

SUDO=""
[ "$(id -u)" -eq 0 ] || SUDO="sudo"

# 1. system packages
if ! command -v python3.12 >/dev/null || ! command -v ffmpeg >/dev/null; then
  echo "== installing system packages (python3.12, venv, ffmpeg)"
  $SUDO apt-get update
  $SUDO apt-get install -y python3.12 python3.12-venv ffmpeg curl
fi

# 2. Python venv + requirements
echo "== creating venv and installing requirements"
python3.12 -m venv venv
venv/bin/pip install --upgrade pip -q
venv/bin/pip install -q -r requirements.txt

# 3. config
if [ ! -f config.yml ]; then
  cp config.example.yml config.yml
  echo "== created config.yml (edit persona/keys as you like)"
fi

# 4. verify (setup checks; keys you have not added yet are reported as FAIL)
echo "== verifying installation"
set +e
venv/bin/python watch_bot.py -c config.yml --check
RC=$?
set -e
if [ "$RC" -ne 0 ]; then
  echo
  echo "== server code is installed, but some checks above are FAIL (keys not added yet):"
  echo "   cd server"
  echo "   echo 'POLLINATIONS_API_KEY=...' > .env      # needed for ASR + chat"
  echo "   echo '...your_groq_key...' > groq.key       # optional fallback"
  echo "   echo '...your_cartesia_key...' > cartesia.key  # optional TTS primary"
  echo "   venv/bin/python watch_bot.py -c config.yml --check"
fi
echo "== done. Start with: server/venv/bin/python server/watch_bot.py -c server/config.yml"
