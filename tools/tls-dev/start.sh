#!/bin/sh
# Temporary HTTPS in front of the plain-HTTP miniagent server, so a phone gets
# the secure context Chrome needs to install the PWA.
#
#   tools/tls-dev/gen.sh            # once, to mint the CA and leaf
#   tools/tls-dev/start.sh          # socat on :8443, CA download on :8444
#   tools/tls-dev/stop.sh
#
# This is a testing rig, not a deployment. The TLS front has no authentication
# of its own, so both listeners bind the LAN address only, and behind them sits
# whatever the miniagent server is -- keep it on the LAN. The server itself stays
# plain HTTP and knows nothing about certificates.
#
# Override with env vars: LAN, UPSTREAM (host:port), HTTPS_PORT, CA_PORT.
# The certificate's SAN must contain the address you browse to; if DHCP moved
# the machine, re-run gen.sh and restart this.

set -e

root=$(cd "$(dirname "$0")/../.." && pwd)
state=${MINIAGENT_TLS_DIR:-$root/.miniagent/tls}

lan=${LAN:-${1:-}}
if [ -z "$lan" ]; then
  lan=$(ip -4 route get 1.1.1.1 2>/dev/null |
    awk '{for (i = 1; i <= NF; i++) if ($i == "src") { print $(i + 1); exit }}')
fi
if [ -z "$lan" ]; then
  echo "start.sh: cannot detect a LAN address; pass one: start.sh 192.168.1.20" >&2
  exit 1
fi

upstream=${UPSTREAM:-$lan:8765}
https_port=${HTTPS_PORT:-8443}
ca_port=${CA_PORT:-8444}
dashed=$(printf '%s' "$lan" | tr . -)

if [ ! -f "$state/fullchain.pem" ] || [ ! -f "$state/server.key" ]; then
  echo "start.sh: no certificate in $state -- run tools/tls-dev/gen.sh $lan" >&2
  exit 1
fi

start() {
  pidfile=$1
  shift
  logfile=${pidfile%.pid}.log
  if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    echo "already running: $(basename "$pidfile" .pid) ($(cat "$pidfile"))"
    return
  fi
  setsid nohup "$@" > "$logfile" 2>&1 < /dev/null &
  echo $! > "$pidfile"
}

start "$state/socat.pid" socat \
  "OPENSSL-LISTEN:$https_port,bind=$lan,reuseaddr,fork,cert=$state/fullchain.pem,key=$state/server.key,verify=0" \
  "TCP:$upstream"

start "$state/http.pid" python3 -m http.server "$ca_port" \
  --bind "$lan" --directory "$state/public"

sleep 1
echo "PWA (trust the CA first):  https://mock.$dashed.sslip.io:$https_port/"
echo "                  or the IP: https://$lan:$https_port/"
echo "download the CA:           http://$lan:$ca_port/ca.crt   (or ca.der)"
echo "the app needs --allow-host mock.$dashed.sslip.io (and the IP form works without it)"
