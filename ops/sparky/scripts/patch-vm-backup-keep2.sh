#!/usr/bin/env bash
set -euo pipefail

NS="monitoring"
CJ="victoriametrics-backup"
BACKUP_DIR="/tmp/cronjob-patch-backups-$(date +%Y%m%d-%H%M%S)"
mkdir -p "${BACKUP_DIR}"
kubectl get cronjob "${CJ}" -n "${NS}" -o json > "${BACKUP_DIR}/${NS}-${CJ}.json"

python3 - "${NS}" "${CJ}" <<'PYEOF'
import json, subprocess, sys

ns, cj = sys.argv[1:]
doc = json.loads(subprocess.check_output(["kubectl", "get", "cronjob", cj, "-n", ns, "-o", "json"]))
containers = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]

prune_block = r'''
VM_URL="http://victoriametrics.monitoring.svc.cluster.local:8428"
KEEP=2
DRY_RUN="${VM_PRUNE_DRY_RUN:-0}"
echo "Podando snapshots de VictoriaMetrics (conservar ${KEEP})..."
if command -v curl >/dev/null 2>&1; then
  LIST_JSON="$(curl -fsS "${VM_URL}/snapshot/list")"
else
  LIST_JSON="$(wget -qO- "${VM_URL}/snapshot/list")"
fi
echo "$LIST_JSON" | grep -q '"status":"ok"' || { echo "WARN: respuesta inválida de /snapshot/list"; exit 0; }
SNAPS="$(printf '%s' "$LIST_JSON" | tr ',' '\n' | sed -n 's/.*"snapshots":\[//; s/.*"\([^"]*\)".*/\1/' | grep -v '^$' | sort -r || true)"
COUNT="$(printf '%s\n' "$SNAPS" | grep -c . || true)"
[ "$COUNT" -gt "$KEEP" ] || { echo "Nada que podar (total=${COUNT})."; exit 0; }
TO_DEL="$(printf '%s\n' "$SNAPS" | tail -n +$((KEEP + 1)))"
for s in $TO_DEL; do
  if [ "$DRY_RUN" = "1" ]; then
    echo "DRY_RUN DELETE $s"
  else
    echo "DELETE $s"
    if command -v curl >/dev/null 2>&1; then
      curl -fsS -X POST -H "Content-Type: application/json" -d "{\"snapshot\":\"${s}\"}" "${VM_URL}/snapshot/delete"
    else
      wget -qO- --method=POST --header="Content-Type: application/json" --body-data="{\"snapshot\":\"${s}\"}" "${VM_URL}/snapshot/delete"
    fi
    echo ""
  fi
done
'''.strip()

for idx, c in enumerate(containers):
    cmd = c.get("command") or []
    if len(cmd) >= 3 and cmd[1] == "-c":
        script = cmd[2]
        if "snapshot/delete" in script:
            print(f"SKIP {ns}/{cj}: ya contiene poda de snapshots")
            sys.exit(0)
        new_script = script.rstrip() + "\n" + prune_block + "\n"
        patch = [{"op": "replace", "path": f"/spec/jobTemplate/spec/template/spec/containers/{idx}/command/2", "value": new_script}]
        subprocess.run(
            ["kubectl", "patch", "cronjob", cj, "-n", ns, "--type=json", "-p", json.dumps(patch)],
            check=True,
        )
        print(f"PATCHED {ns}/{cj}")
        sys.exit(0)

raise SystemExit(f"ERROR {ns}/{cj}: command [-c, ...] no encontrado")
PYEOF
