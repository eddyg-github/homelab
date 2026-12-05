#!/usr/bin/env bash
set -euo pipefail

echo "=== PODS NO RUNNING/COMPLETED ==="
kubectl get pods -A | grep -vE "Running|Completed" || echo "Todos Running/Completed"

echo "=== APPS ARGOCD NO HEALTHY ==="
kubectl get applications -n argocd | grep -v "Healthy" || echo "Todas Healthy"

echo "=== DELAYS EN APPS/ ==="
grep -rnE "sleep |boot-delay" apps/ | head -n 40 || true

echo "=== CRONJOBS ACTUALES ==="
kubectl get cronjobs -A -o custom-columns="NS:.metadata.namespace,NAME:.metadata.name,SCHED:.spec.schedule,SUSP:.spec.suspend"
