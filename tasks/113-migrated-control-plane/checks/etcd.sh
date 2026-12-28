#!/usr/bin/env bash
set -euo pipefail

CP="${CLUSTER_NAME}-control-plane"
kubectl get --raw /healthz | grep -qx ok
docker exec "$CP" grep -q -- '--etcd-servers=https://127.0.0.1:2379' \
  /etc/kubernetes/manifests/kube-apiserver.yaml
if docker exec "$CP" grep -q 'etcd.external.cka.invalid' \
  /etc/kubernetes/manifests/kube-apiserver.yaml; then
  echo "API server still points at the external etcd" >&2
  exit 1
fi
