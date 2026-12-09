#!/usr/bin/env bash
set -euo pipefail
# Deliberately delegates to verified release startup. It never rolls SQLite backward.
if [[ $# != 2 ]]; then
  echo 'Usage: rollback.sh /path/previous-deploy.env /path/previous-release.json' >&2
  echo 'Only use with data schema compatible with the previous release; otherwise restore a backup on an empty target.' >&2
  exit 2
fi
exec python3 "$(dirname "$0")/tpv.py" --env "$1" start --release "$2"
