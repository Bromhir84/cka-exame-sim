#!/usr/bin/env bash
set -euo pipefail

NODE="${CLUSTER_NAME}-control-plane"
READY=$(kubectl get node "$NODE" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')
[ "$READY" = "True" ]
if kubectl get node node-migrated >/dev/null 2>&1; then
  echo "node node-migrated is still registered" >&2
  exit 1
fi
