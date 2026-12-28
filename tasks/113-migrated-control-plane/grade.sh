#!/usr/bin/env bash
set -euo pipefail

bash "$(dirname "$0")/checks/etcd.sh"
bash "$(dirname "$0")/checks/node.sh"
bash "$(dirname "$0")/checks/workload.sh"
