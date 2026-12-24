#!/bin/bash
# Removes shell-mcp from this host. Keeps /etc/shell-mcp (token, settings) and
# /var/lib/shell-mcp (job output) unless called with --purge. cloudflared-shell
# is stopped and disabled if it is there; its token file stays.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
[ $# = 0 ] || [ "$*" = --purge ] || { echo "usage: uninstall.sh [--purge]" >&2; exit 1; }

for u in cloudflared-shell shell-mcp; do
  if [ -f "/etc/systemd/system/$u.service" ]; then
    systemctl disable --now "$u"
    rm -f "/etc/systemd/system/$u.service"
  fi
done
systemctl daemon-reload
if nft list table inet shell_mcp >/dev/null 2>&1; then nft delete table inet shell_mcp; fi
if ip link show shellmcp0 >/dev/null 2>&1; then ip link del shellmcp0; fi
rm -rf /opt/shell-mcp
if [ "${1:-}" = --purge ]; then rm -rf /etc/shell-mcp /var/lib/shell-mcp; fi
echo "shell-mcp is removed"
