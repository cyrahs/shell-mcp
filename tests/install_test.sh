#!/bin/bash
# Installs, checks, reruns and removes shell-mcp for real. For CI and throwaway
# machines only: it ends with uninstall.sh --purge.
set -euo pipefail
cd "$(dirname "$0")/.."
ARGS=(--name shell-test --address 10.99.99.1 --host shell.test.example.com)
PY=/opt/shell-mcp/venv/bin/python
[ ! -e /etc/shell-mcp ] || { echo "shell-mcp is already on this machine"; exit 1; }
say() { echo; echo "== $*"; }
refused() { if ./install.sh "$@" > /tmp/out 2>&1; then echo "not refused: $*"; exit 1; fi; tail -n 1 /tmp/out; }
rules() { nft list ruleset | grep -v 'counter packets' ; }

nft add table inet other_test
nft add chain inet other_test keep
before=$(rules)

say "refused before anything is changed"
refused "${ARGS[@]}"
refused --name shell-test --host shell.test.example.com --address 127.0.0.1 --new-token
refused --name shell-test --host shell.test.example.com --address 8.8.8.8 --new-token
refused --name shell_test --host shell.test.example.com --address 10.99.99.1 --new-token
[ ! -e /etc/shell-mcp ] && [ ! -e /opt/shell-mcp ] || { echo "a refused run left files"; exit 1; }

say "--check changes nothing"
./install.sh --check --new-token "${ARGS[@]}"
[ ! -e /etc/shell-mcp ] && [ ! -e /opt/shell-mcp ] || { echo "--check left files"; exit 1; }

say "install with a token that is already there"
install -d -m 700 /etc/shell-mcp
(umask 077; openssl rand -hex 32 > /etc/shell-mcp/tokens)
sum=$(sha256sum /etc/shell-mcp/tokens)
./install.sh "${ARGS[@]}" 2>&1 | tee /tmp/install.log
if grep -qF -f /etc/shell-mcp/tokens /tmp/install.log; then echo "the token was printed"; exit 1; fi
"$PY" check.py --restart

say "run again: same token and settings, a second address is refused"
./install.sh
[ "$sum" = "$(sha256sum /etc/shell-mcp/tokens)" ]
refused "${ARGS[@]:0:2}" --address 10.99.99.2
"$PY" check.py

say "modes, other rules, nftables.service"
stat -c '%a %n' /etc/shell-mcp /etc/shell-mcp/* /opt/shell-mcp /var/lib/shell-mcp
[ "$(stat -c %a /etc/shell-mcp/tokens /etc/shell-mcp/env | sort -u)" = 600 ]
nft list table inet other_test
echo "nftables.service: $(systemctl is-enabled nftables 2>&1 || true)"

say "uninstall keeps the token, --purge removes it"
./uninstall.sh
[ "$sum" = "$(sha256sum /etc/shell-mcp/tokens)" ]
[ "$before" = "$(rules)" ] || { echo "other rules changed"; diff <(echo "$before") <(rules); exit 1; }
if ip link show shellmcp0 2>/dev/null; then exit 1; fi
./install.sh
./uninstall.sh --purge
[ ! -e /etc/shell-mcp ] && [ ! -e /opt/shell-mcp ] && [ ! -e /var/lib/shell-mcp ]
nft delete table inet other_test
echo; echo "ALL PASSED"
