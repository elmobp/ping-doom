#!/usr/bin/env bash
# doom-over-icmp convenience wrapper
# Usage:
#   sudo ./doom.sh serve  DOOM1.WAD
#   sudo ./doom.sh play   1.2.3.4
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS="$SCRIPT_DIR/scripts"

if [[ $EUID -ne 0 ]]; then
    echo "error: raw ICMP sockets require root."
    echo "       re-run with: sudo $0 $*"
    exit 1
fi

cmd="${1:-}"
shift || true

case "$cmd" in
  serve|server)
    python3 "$SCRIPTS/server.py" --wad "${1:?Usage: doom.sh serve <WAD-file>}" "${@:2}"
    ;;
  play|client)
    python3 "$SCRIPTS/client.py" --server "${1:?Usage: doom.sh play <server-ip>}" "${@:2}"
    ;;
  *)
    echo "Usage:"
    echo "  sudo $0 serve <WAD-file>   [--bind IP]"
    echo "  sudo $0 play  <server-ip>  [--engine <name>] [--workers N] [--doom-args '...']"
    exit 1
    ;;
esac
