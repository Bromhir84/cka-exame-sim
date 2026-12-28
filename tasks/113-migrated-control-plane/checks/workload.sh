#!/usr/bin/env bash
set -euo pipefail

kubectl -n migrated rollout status deploy/web --timeout=120s
READY=$(kubectl -n migrated get deploy web -o jsonpath='{.status.readyReplicas}')
[ "$READY" = "1" ]
