#!/usr/bin/env bash
# Daily low-impact storage hygiene for EventLens cloud Demo VM (`eventlens-demo-01`).
# Safely bounds SQLite growth, prunes dangling dashboard git objects, rotates aged
# bridge quote files (>7d), and vacuums systemd journals WITHOUT ever truncating
# `execution-events.jsonl` (whose byte offset is tracked by `cli-demo-broker.sqlite`).
set -euo pipefail

STATE_DIR="/var/lib/eventlens"
DATA_DIR="${STATE_DIR}/data"
BRIDGE_DIR="${STATE_DIR}/bridge"
DASH_REPO="${STATE_DIR}/dashboard-export/repo"
PYTHON_BIN="/opt/eventlens/.venv/bin/python"
LOCK_FILE="${STATE_DIR}/.storage_maintenance.lock"

PAYLOAD_RETENTION_HOURS="${PAYLOAD_RETENTION_HOURS:-48}"
EMPTY_POLL_RETENTION_DAYS="${EMPTY_POLL_RETENTION_DAYS:-14}"
QUOTE_RETENTION_DAYS="${QUOTE_RETENTION_DAYS:-30}"
BRIDGE_QUOTE_RETENTION_DAYS="${BRIDGE_QUOTE_RETENTION_DAYS:-7}"

exec 8>"${LOCK_FILE}"
if ! flock -n 8; then
  echo "EVENTLENS_STORAGE_MAINTENANCE|status=skipped|reason=lock_busy"
  exit 0
fi

# 1. Online SQLite retention pruning + non-blocking WAL checkpoints (run as eventlens)
PRUNE_OUT="$(
  sudo -u eventlens "${PYTHON_BIN}" - "${DATA_DIR}" "${PAYLOAD_RETENTION_HOURS}" "${EMPTY_POLL_RETENTION_DAYS}" "${QUOTE_RETENTION_DAYS}" <<'PY'
import pathlib, sqlite3, sys
from eventlens.observer import ObserverStore
from eventlens.quotes import QuoteStore

data_dir = pathlib.Path(sys.argv[1])
payload_h = float(sys.argv[2])
poll_d = float(sys.argv[3])
quote_d = float(sys.argv[4])

obs_res = {"deleted_empty_polls": 0, "deleted_orphan_payloads": 0, "stubbed_payloads": 0}
obs_db = data_dir / "observer.sqlite"
if obs_db.exists():
    st = ObserverStore(obs_db)
    try:
        obs_res = st.prune_old_payloads(
            payload_retention_hours=payload_h,
            empty_poll_retention_days=poll_d,
        )
    finally:
        st.close()

q_res = {"deleted_observations": 0, "deleted_sessions": 0}
q_db = data_dir / "live-quotes.sqlite"
if q_db.exists():
    qs = QuoteStore(q_db)
    try:
        q_res = qs.prune_old_observations(retention_days=quote_d)
    finally:
        qs.close()

# Gentle non-blocking WAL checkpoints across runtime SQLite stores
ckpt_ok = 0
for name in (
    "shadow-ledger.sqlite",
    "cli-demo-broker.sqlite",
    "live-quotes.sqlite",
    "observer.sqlite",
    "v3-multi-asset.sqlite",
    "evolution.sqlite",
):
    p = data_dir / name
    if not p.exists():
        continue
    con = sqlite3.connect(str(p), timeout=15)
    try:
        con.execute("PRAGMA busy_timeout=15000")
        con.execute("PRAGMA wal_checkpoint(PASSIVE)")
        ckpt_ok += 1
    finally:
        con.close()

print(
    f"obs_stubbed={obs_res['stubbed_payloads']}|obs_orphans={obs_res['deleted_orphan_payloads']}"
    f"|obs_polls={obs_res['deleted_empty_polls']}|quotes_pruned={q_res['deleted_observations']}"
    f"|quote_sessions={q_res['deleted_sessions']}|wal_ckpts={ckpt_ok}"
)
PY
)"

# 2. Prune dangling git objects in dashboard-export repo (serialized under eventlens publish lock)
DASH_MB="none"
if [[ -d "${DASH_REPO}/.git" ]]; then
  sudo -u eventlens bash -euo pipefail -c '
    DASH_LOCK="$1"
    DASH_REPO="$2"
    exec 9>"${DASH_LOCK}"
    if flock -w 60 9; then
      git -C "${DASH_REPO}" reflog expire --expire=now --all >/dev/null 2>&1 || true
      git -C "${DASH_REPO}" gc --prune=now --quiet >/dev/null 2>&1 || true
    fi
  ' _ "${STATE_DIR}/dashboard-export/.publish.lock" "${DASH_REPO}"
  DASH_MB="$(du -sm "${DASH_REPO}" 2>/dev/null | awk '{print $1}' || echo none)"
fi

# 3. Remove rotated bridge quote files older than 7 days (never touch active files or execution-events.jsonl)
REMOVED_QUOTES=0
if [[ -d "${BRIDGE_DIR}" ]]; then
  while IFS= read -r f; do
    [[ -n "${f}" ]] || continue
    rm -f "${f}"
    REMOVED_QUOTES=$((REMOVED_QUOTES + 1))
  done < <(find "${BRIDGE_DIR}" -maxdepth 1 -type f -name 'quotes-*.jsonl' -mtime "+${BRIDGE_QUOTE_RETENTION_DAYS}" 2>/dev/null)
fi

# 4. Keep systemd journal bounded
journalctl --vacuum-size=100M >/dev/null 2>&1 || true

DISK_PCT="$(df -h / | awk 'NR==2 {print $5}')"
DISK_AVAIL="$(df -h / | awk 'NR==2 {print $4}')"
echo "EVENTLENS_STORAGE_MAINTENANCE|status=ok|${PRUNE_OUT}|dash_repo_mb=${DASH_MB}|old_quote_files_removed=${REMOVED_QUOTES}|disk_used=${DISK_PCT}|disk_avail=${DISK_AVAIL}"
