#!/usr/bin/env sh
# Double-click or ./run.sh: the first run creates the environment, then Kora starts and the browser opens.
cd "$(dirname "$0")" || exit 1
exec python3 run.py "$@"
