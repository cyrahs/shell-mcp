#!/bin/bash
# Installs or updates shell-mcp on this host. Run as root from a checkout.
#
#   ./install.sh --check --name shell-HOST --address 10.99.99.1 --host shell.HOST.example.com
#   ./install.sh         --name shell-HOST --address 10.99.99.1 --host shell.HOST.example.com
#   ./install.sh         (update: name, address and host come from /etc/shell-mcp/env)
#
#   --check         only the checks, changes nothing
#   --new-token     make a bearer token if there is none yet (never printed)
#   --python PATH   Python for the venv, 3.11 or newer (default /usr/bin/python3)
#
# All checks come before the first change, any error stops the script, and it is
# safe to run again. An existing token and /etc/shell-mcp/env are never changed.
# It touches only its own nft table (inet shell_mcp), its own interface
# (shellmcp0) and its own unit, and never enables nftables.service, whose config
# flushes every other rule.
set -euo pipefail
umask 077

NAME='' ADDRESS='' HOST='' PY=/usr/bin/python3 CHECK=0 NEW_TOKEN=0
APP=/opt/shell-mcp ETC=/etc/shell-mcp UNIT=/etc/systemd/system/shell-mcp.service PORT=8765

die() { echo "STOP: $*" >&2; exit 1; }
ok() { echo "ok    $*"; }

while [ $# -gt 0 ]; do
  case $1 in
    --name|--address|--host|--python)
      [ $# -ge 2 ] || die "$1 needs a value"
      case $1 in --name) NAME=$2 ;; --address) ADDRESS=$2 ;; --host) HOST=$2 ;; --python) PY=$2 ;; esac
      shift 2 ;;
    --check) CHECK=1; shift ;;
    --new-token) NEW_TOKEN=1; shift ;;
    *) die "unknown option: $1" ;;
  esac
done

# ---------- checks, nothing is changed ----------
SRC=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
for f in server.py requirements.lock shell-mcp.service shell-mcp.nft; do [ -f "$SRC/$f" ] || die "$SRC/$f is missing"; done
[ "$(id -u)" = 0 ] || die "run as root"
[ -d /run/systemd/system ] || die "systemd is not running"
for c in systemctl systemd-run ip ss modprobe nft install; do command -v "$c" >/dev/null || die "command not found: $c"; done
for c in ip modprobe nft; do [ -x "/usr/sbin/$c" ] || die "shell-mcp.service needs /usr/sbin/$c"; done
"$PY" -c 'import sys, venv, ensurepip; sys.exit(sys.version_info < (3, 11))' 2>/dev/null \
  || die "$PY must be Python 3.11 or newer with venv and ensurepip (Debian: apt-get install python3-venv)"
ok "root, systemd, commands, $("$PY" --version)"

setting() { sed -n "s/^$1=//p" "$ETC/env" | tail -n 1; }
if [ -f "$ETC/env" ]; then
  cur_host=$(setting SHELL_MCP_ALLOWED_HOSTS); cur_host=${cur_host%%,*}
  [ -z "$NAME" ] || [ "$NAME" = "$(setting SHELL_MCP_NAME)" ] || die "--name differs from $ETC/env; edit that file first"
  [ -z "$ADDRESS" ] || [ "$ADDRESS" = "$(setting SHELL_MCP_HOST)" ] || die "--address differs from $ETC/env; edit that file first"
  [ -z "$HOST" ] || [ "$HOST" = "$cur_host" ] || die "--host differs from $ETC/env; edit that file first"
  p=$(setting SHELL_MCP_PORT); [ -z "$p" ] || [ "$p" = "$PORT" ] || die "SHELL_MCP_PORT=$p: this script only knows $PORT"
  NAME=$(setting SHELL_MCP_NAME) ADDRESS=$(setting SHELL_MCP_HOST) HOST=$cur_host
fi
[[ $NAME =~ ^[A-Za-z0-9-]+$ ]] || die "--name: letters, digits and - only"
[[ $HOST =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || die "--host: a hostname without a port"
"$PY" - "$ADDRESS" <<'PY' || die "--address must be a private IPv4 address that is not loopback or link-local"
import ipaddress, sys
try:
    a = ipaddress.IPv4Address(sys.argv[1])
except ValueError:
    sys.exit(1)
sys.exit(not a.is_private or a.is_loopback or a.is_link_local or a.is_unspecified)
PY
used=$(ip -o -4 addr show | awk -v a="$ADDRESS" '$2 != "shellmcp0" { split($4, x, "/"); if (x[1] == a) print $2 }')
[ -z "$used" ] || die "$ADDRESS is already on interface $used"
ok "name $NAME, address $ADDRESS, host $HOST"

if ! systemctl is-active --quiet shell-mcp; then
  [ -z "$(ss -ltnH "sport = :$PORT")" ] || die "something else listens on port $PORT"
fi
modprobe -n dummy >/dev/null 2>&1 || [ -d /sys/module/dummy ] || die "this kernel has no dummy driver (modinfo -n dummy)"
nft -c -f "$SRC/shell-mcp.nft" || die "nft does not accept shell-mcp.nft"
ok "port $PORT, dummy driver, nft"

token_ok() { [ -f "$ETC/tokens" ] && grep -qE '^[[:space:]]*[^#[:space:]][^[:space:]]{31,}[[:space:]]*$' "$ETC/tokens"; }
if token_ok; then ok "bearer token present in $ETC/tokens"
elif [ -s "$ETC/tokens" ]; then die "$ETC/tokens has no usable token (one per line, at least 32 characters)"
elif [ "$NEW_TOKEN" = 1 ]; then ok "a new bearer token will be made"
else die "no bearer token in $ETC/tokens; put one there (0600) or use --new-token"; fi

if [ "$CHECK" = 1 ]; then echo "CHECKS PASSED, nothing was changed"; exit 0; fi

# ---------- install ----------
started=$(date '+%Y-%m-%d %H:%M:%S')
trap 'echo "FAILED on line $LINENO. Look at: systemctl status shell-mcp --no-pager. To go back: uninstall.sh, or an older commit'"'"'s install.sh" >&2' ERR
install -d -m 700 "$APP" "$ETC"
install -m 600 "$SRC/server.py" "$SRC/requirements.lock" "$APP/"
[ -x "$APP/venv/bin/python" ] || "$PY" -m venv "$APP/venv"
"$APP/venv/bin/python" -m pip install -q --disable-pip-version-check --require-hashes --only-binary :all: -r "$APP/requirements.lock"
ok "code and packages in $APP"

token_ok || "$PY" -c 'import secrets; print(secrets.token_hex(32))' > "$ETC/tokens"
chmod 600 "$ETC/tokens"
if [ ! -f "$ETC/env" ]; then
  printf 'SHELL_MCP_NAME=%s\nSHELL_MCP_ALLOWED_HOSTS=%s,%s:*\nSHELL_MCP_HOST=%s\n' "$NAME" "$HOST" "$HOST" "$ADDRESS" > "$ETC/env"
fi
chmod 600 "$ETC/env"
install -m 600 "$SRC/shell-mcp.nft" "$ETC/shell-mcp.nft"
install -m 644 "$SRC/shell-mcp.service" "$UNIT"
# SELinux: give the new files the labels the policy has for these paths.
if command -v restorecon >/dev/null; then restorecon -RF "$APP" "$ETC" "$UNIT"; fi
systemctl daemon-reload
systemctl enable --quiet shell-mcp
systemctl restart shell-mcp
ok "service started"

# ---------- checks on the running service ----------
code() { "$APP/venv/bin/python" - "$1" "$2" <<'PY'
import sys, urllib.error, urllib.request
req = urllib.request.Request(sys.argv[2], method=sys.argv[1], data=b"{}" if sys.argv[1] == "POST" else None)
try:
    print(urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5).status)
except urllib.error.HTTPError as e:
    print(e.code)
except OSError:
    print("none")
PY
}
fail() {
  trap - ERR
  echo "FAILED: $*" >&2
  systemctl status shell-mcp --no-pager -n 0 >&2 || true
  journalctl -u shell-mcp --no-pager -n 30 --since "$started" >&2 || true
  if command -v getenforce >/dev/null && [ "$(getenforce)" = Enforcing ]; then
    echo "SELinux denials, if any: ausearch -m avc,user_avc -ts recent" >&2
  fi
  exit 1
}
got=none
for _ in $(seq 30); do got=$(code GET "http://$ADDRESS:$PORT/healthz"); [ "$got" = 200 ] && break; sleep 1; done
[ "$got" = 200 ] || fail "no answer on http://$ADDRESS:$PORT/healthz"
[ "$(code POST "http://$ADDRESS:$PORT/mcp")" = 401 ] || fail "a call without a token was not refused"
[ "$(ss -ltnH "sport = :$PORT" | awk '{print $4}')" = "$ADDRESS:$PORT" ] || fail "it listens on more than $ADDRESS:$PORT"
[[ $(nft list table inet shell_mcp) == *"dport $PORT "*drop* ]] || fail "the nft rule is missing"
ok "answers on $ADDRESS:$PORT only, 401 without a token, nft rule loaded"
echo "INSTALLED. Next: $APP/venv/bin/python $SRC/check.py"
