#!/bin/sh
# Mint a throwaway CA and a server certificate for testing the PWA on a phone.
#
#   tools/tls-dev/gen.sh              # uses the LAN address it detects
#   tools/tls-dev/gen.sh 10.20.30.17  # or name it explicitly
#   tools/tls-dev/gen.sh --force      # also re-mint the CA (phone must re-trust)
#
# Everything is written to $MINIAGENT_TLS_DIR (default: <repo>/.miniagent/tls),
# which is gitignored. Nothing generated here belongs in the repository, and
# nothing here is a real deployment: this CA is trusted only by devices you
# install it on by hand.
#
# The CA is kept if it already exists, because a phone may already trust it.
# The leaf is re-minted on every run, so a changed LAN address just works.
# The leaf's start date is backdated two days: a phone whose clock is slightly
# off otherwise reports a freshly issued certificate as "not yet valid".

set -e

root=$(cd "$(dirname "$0")/../.." && pwd)
state=${MINIAGENT_TLS_DIR:-$root/.miniagent/tls}

force=0
lan=
for arg in "$@"; do
  case "$arg" in
    --force) force=1 ;;
    -h|--help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) lan=$arg ;;
  esac
done

if [ -z "$lan" ]; then
  lan=$(ip -4 route get 1.1.1.1 2>/dev/null |
    awk '{for (i = 1; i <= NF; i++) if ($i == "src") { print $(i + 1); exit }}')
fi
if [ -z "$lan" ]; then
  echo "gen.sh: cannot detect a LAN address; pass one: gen.sh 10.20.30.170" >&2
  exit 1
fi

dashed=$(printf '%s' "$lan" | tr . -)
# sslip.io is public wildcard DNS that resolves <dashed-ip>.sslip.io to that IP,
# so the phone can use a hostname (and the proxy Host check a name) instead of a
# bare IP. It serves DNS only -- trust still comes from the CA below.
mock="mock.$dashed.sslip.io"
host=$(hostname 2>/dev/null || echo localhost)

mkdir -p "$state/public"
cd "$state"

if [ "$force" = 1 ] || [ ! -f ca.key ] || [ ! -f ca.crt ]; then
  echo "minting CA (90 days)"
  openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 90 \
    -keyout ca.key -out ca.crt \
    -subj "/O=miniagent/CN=miniagent temporary CA" \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash" 2>/dev/null
else
  echo "keeping existing CA (--force re-mints it, and the phone must re-trust)"
fi

echo "minting leaf for $mock"
openssl req -new -newkey rsa:2048 -nodes -sha256 \
  -keyout server.key -out server.csr -subj "/CN=$mock" 2>/dev/null

ext=$(mktemp)
trap 'rm -f "$ext"' EXIT
cat > "$ext" <<EOF
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid:always
subjectAltName=DNS:$mock,DNS:$dashed.sslip.io,DNS:$host,DNS:localhost,IP:$lan,IP:127.0.0.1
EOF

if openssl x509 -help 2>&1 | grep -q -- '-not_before'; then
  not_before=$(date -u -d '2 days ago' +%Y%m%d%H%M%SZ)
  not_after=$(date -u -d '+90 days' +%Y%m%d%H%M%SZ)
  openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
    -extfile "$ext" -not_before "$not_before" -not_after "$not_after" \
    -out server.crt 2>/dev/null
else
  openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
    -extfile "$ext" -days 90 -sha256 -out server.crt 2>/dev/null
fi

# socat wants the leaf and the CA in one file; the phone downloads the CA alone.
cat server.crt ca.crt > fullchain.pem
cp ca.crt public/ca.crt
openssl x509 -in ca.crt -outform der -out public/ca.der
rm -f server.csr

echo "ok: $state"
echo "  start the front:  tools/tls-dev/start.sh $lan"
echo "  CA for the phone: http://$lan:8444/ca.crt  (or /ca.der)"
