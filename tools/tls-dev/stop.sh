#!/bin/sh
# Stop the temporary TLS front and the CA download started by start.sh.
set -e

root=$(cd "$(dirname "$0")/../.." && pwd)
state=${MINIAGENT_TLS_DIR:-$root/.miniagent/tls}

for name in socat http; do
  pidfile="$state/$name.pid"
  [ -f "$pidfile" ] || continue
  pid=$(cat "$pidfile")
  if kill "$pid" 2>/dev/null; then
    echo "stopped $name ($pid)"
  else
    echo "$name: not running"
  fi
  rm -f "$pidfile"
done
