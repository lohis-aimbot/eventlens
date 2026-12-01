#!/usr/bin/env bash
# Compile libtcpkeepalive.so for LD_PRELOAD inside the headless cTrader CLI container
# so every IPv4/IPv6 TCP stream socket enables SO_KEEPALIVE (15s/5s/3) and TCP_USER_TIMEOUT (25s).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_C="${SCRIPT_DIR}/tcp_keepalive_preload.c"
ALGO_OUT_DIR="${ALGO_OUT_DIR:-/var/lib/eventlens/algo}"
OUT_SO="${ALGO_OUT_DIR}/libtcpkeepalive.so"
TMP_SO="${OUT_SO}.tmp.$$"

mkdir -p "${ALGO_OUT_DIR}"

gcc -O2 -Wall -Wextra -Werror -fPIC -shared "${SRC_C}" -o "${TMP_SO}" -ldl

if [[ "${EUID}" -eq 0 ]]; then
  chown root:root "${TMP_SO}"
fi
chmod 0644 "${TMP_SO}"
mv -f "${TMP_SO}" "${OUT_SO}"

LD_PRELOAD="${OUT_SO}" python3 -c "
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
assert s.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0, 'SO_KEEPALIVE not enabled'
if hasattr(socket, 'TCP_USER_TIMEOUT'):
    assert s.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT) == 25000, 'TCP_USER_TIMEOUT not set'
s.close()
"

echo "Built and verified ${OUT_SO} successfully."
