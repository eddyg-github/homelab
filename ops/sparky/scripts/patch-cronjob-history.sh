#!/usr/bin/env bash
set -euo pipefail

kubectl get cronjob -A --no-headers | awk '{print $1, $2}' | while read -r ns name; do
  kubectl patch cronjob "$name" -n "$ns" --type=merge \
    -p '{"spec":{"successfulJobsHistoryLimit":2,"failedJobsHistoryLimit":1}}'
done
