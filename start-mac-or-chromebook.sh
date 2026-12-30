#!/bin/sh
# Mac and Chromebook (Linux) launcher:  sh start-mac-or-chromebook.sh
cd "$(dirname "$0")" || exit 1
if ! command -v python3 >/dev/null 2>&1; then
  echo "PhoneDrop needs Python 3."
  echo "Mac: install it from https://www.python.org/downloads/"
  echo "Chromebook: run  sudo apt install python3"
  exit 1
fi
exec python3 phonedrop.py "$@"
