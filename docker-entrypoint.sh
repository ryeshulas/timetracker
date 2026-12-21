#!/bin/sh
# Make sure the data folder is writable, then run the app as a normal user.
# PUID/PGID choose that user (default 1000). If the folder can't be made
# writable for it (some NAS or Windows mounts), the app runs as root instead.
set -e
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
DATA_DIR="$(dirname "${TIMETRACKER_DB:-/data/timetracker.db}")"

if [ "$(id -u)" = "0" ]; then
  mkdir -p "$DATA_DIR"
  chown -R "$PUID:$PGID" "$DATA_DIR" 2>/dev/null || true
  if setpriv --reuid="$PUID" --regid="$PGID" --clear-groups sh -c "touch '$DATA_DIR/.write-test' && rm -f '$DATA_DIR/.write-test'" 2>/dev/null; then
    export HOME=/home/app
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
  fi
  echo "timetracker: $DATA_DIR is not writable by uid $PUID, running as root" >&2
fi
exec "$@"
