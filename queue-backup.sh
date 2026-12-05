#!/usr/bin/env bash
set -euo pipefail

JOB_NAME="${1:?Falta nombre de job}"
CMD="${2:?Falta comando de backup}"
MAX_WAIT="${3:-7200}"
BOOT_WINDOW="${4:-3600}"

mkdir -p /tmp/backup-queue
LOCK_FILE="/tmp/backup-queue/${JOB_NAME}.lock"
LOG_FILE="/tmp/backup-queue/${JOB_NAME}.log"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "[queue] ${JOB_NAME} ya encolado o en ejecucion; se omite duplicado." >> "$LOG_FILE"
  exit 0
fi

(
  flock 9
  {
    echo "=== [$(date -Iseconds)] Encolado ${JOB_NAME} ==="
    /home/user/homelab/wait-for-stability.sh "$MAX_WAIT" "$BOOT_WINDOW"
    echo "=== [$(date -Iseconds)] Ejecutando: ${CMD} ==="
    bash -c "$CMD"
    echo "=== [$(date -Iseconds)] Finalizado ${JOB_NAME} ==="
  } >> "$LOG_FILE" 2>&1
) >/dev/null 2>&1 &

echo "[queue] ${JOB_NAME} encolado (log: ${LOG_FILE})"
