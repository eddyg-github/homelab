#!/usr/bin/env bash
set -euo pipefail

MAX_WAIT="${1:-7200}"
BOOT_WINDOW="${2:-3600}"
LOAD1_MAX="${LOAD1_MAX:-3.0}"
LOAD5_MAX="${LOAD5_MAX:-2.4}"
IOWAIT_MAX="${IOWAIT_MAX:-20}"
DEV_TARGET="${DEV_TARGET:-sdd}"
DISK_UTIL_MAX="${DISK_UTIL_MAX:-75}"
POLL_SEC="${POLL_SEC:-20}"
STABLE_NEEDED="${STABLE_NEEDED:-3}"

uptime_sec=$(awk '{print int($1)}' /proc/uptime)
if [ "$uptime_sec" -ge "$BOOT_WINDOW" ]; then
  echo "[stability] Uptime ${uptime_sec}s >= ${BOOT_WINDOW}s (sin reinicio reciente). Ejecucion inmediata."
  exit 0
fi

echo "[stability] Reinicio reciente (${uptime_sec}s < ${BOOT_WINDOW}s). Esperando estabilidad (max ${MAX_WAIT}s)..."
start_ts=$(date +%s)
ok_streak=0

read_cpu_stat() {
  awk '/^cpu / {
    idle=$5; iowait=$6;
    total=0; for(i=2;i<=NF;i++) total+=$i;
    print total, idle, iowait; exit
  }' /proc/stat
}

read_disk_io_ms() {
  awk -v dev="$1" '$3 == dev {print $10; exit}' /proc/diskstats
}

while true; do
  now_ts=$(date +%s)
  elapsed=$((now_ts - start_ts))
  if [ "$elapsed" -ge "$MAX_WAIT" ]; then
    echo "[stability] Limite de espera (${MAX_WAIT}s) alcanzado; ejecutando backup."
    exit 0
  fi

  read -r load1 load5 _ < /proc/loadavg
  c1=$(read_cpu_stat)
  d1=$(read_disk_io_ms "$DEV_TARGET" || echo "0")
  sleep "$POLL_SEC"
  c2=$(read_cpu_stat)
  d2=$(read_disk_io_ms "$DEV_TARGET" || echo "0")

  read -r tot1 _ iow1 <<<"$c1"
  read -r tot2 _ iow2 <<<"$c2"
  dtot=$((tot2 - tot1))
  diow=$((iow2 - iow1))
  if [ "$dtot" -gt 0 ] && [ "$diow" -ge 0 ]; then
    iowait_pct=$(awk -v w="$diow" -v t="$dtot" 'BEGIN { printf "%.1f", (w * 100.0) / t }')
  else
    iowait_pct="0.0"
  fi

  ddisk=$((d2 - d1))
  [ "$ddisk" -lt 0 ] && ddisk=0
  disk_busy_pct=$((ddisk * 100 / (POLL_SEC * 1000)))
  [ "$disk_busy_pct" -gt 100 ] && disk_busy_pct=100

  ok=$(awk \
    -v l1="$load1" -v l5="$load5" -v ml1="$LOAD1_MAX" -v ml5="$LOAD5_MAX" \
    -v iw="$iowait_pct" -v miw="$IOWAIT_MAX" \
    -v du="$disk_busy_pct" -v mdu="$DISK_UTIL_MAX" \
    'BEGIN {
      print ((l1+0) <= (ml1+0) && (l5+0) <= (ml5+0) && (iw+0) <= (miw+0) && (du+0) <= (mdu+0)) ? 1 : 0
    }')

  if [ "$ok" -eq 1 ]; then
    ok_streak=$((ok_streak + 1))
    echo "[stability] Muestra estable ($ok_streak/$STABLE_NEEDED): load1=$load1 load5=$load5 iowait=${iowait_pct}% ${DEV_TARGET}_busy=${disk_busy_pct}%"
    [ "$ok_streak" -ge "$STABLE_NEEDED" ] && exit 0
  else
    ok_streak=0
    echo "[stability] Aguardando estabilidad (${elapsed}s/${MAX_WAIT}s): load1=$load1 load5=$load5 iowait=${iowait_pct}% ${DEV_TARGET}_busy=${disk_busy_pct}%"
  fi
done
