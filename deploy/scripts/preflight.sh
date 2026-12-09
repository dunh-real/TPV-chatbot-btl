#!/usr/bin/env bash
set -euo pipefail
if [[ $# -lt 1 ]]; then
  echo 'Usage: preflight.sh /path/deploy.env [options]' >&2
  exit 2
fi
env_path=$1
shift
exec "${TPV_PYTHON:-python3}" "$(dirname "$0")/tpv.py" --env "$env_path" preflight "$@"
