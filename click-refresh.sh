#!/bin/bash
# What the clickable icon runs: set up on first use, then sign in and refresh.
set -euo pipefail
cd "$(dirname "$0")"
if [[ ! -x .venv/bin/python ]]; then
  ./setup.sh
fi
exec ./labrefresh --login
