#!/usr/bin/env bash
set -euo pipefail

CP="${CLUSTER_NAME}-control-plane"

# The only node must also run workloads.
kubectl taint nodes "$CP" node-role.kubernetes.io/control-plane:NoSchedule- || true

kubectl create namespace migrated --dry-run=client -o yaml | kubectl apply -f -
kubectl -n migrated apply -f - <<'EOF'
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  namespace: migrated
spec:
  replicas: 1
  selector:
    matchLabels:
      app: web
  template:
    metadata:
      labels:
        app: web
    spec:
      containers:
        - name: web
          image: nginx:1.27
          ports:
            - containerPort: 80
EOF
kubectl -n migrated rollout status deploy/web --timeout=180s

# Point the API server back at the external etcd this node used before the migration.
docker exec "$CP" grep -q -- '--etcd-servers=https://127.0.0.1:2379' \
  /etc/kubernetes/manifests/kube-apiserver.yaml
docker exec "$CP" cp /etc/kubernetes/manifests/kube-apiserver.yaml \
  /root/kube-apiserver.yaml.cka-orig
docker exec "$CP" sed -i \
  's|--etcd-servers=https://127.0.0.1:2379|--etcd-servers=https://etcd.external.cka.invalid:2379|' \
  /etc/kubernetes/manifests/kube-apiserver.yaml
docker exec "$CP" grep -q 'etcd.external.cka.invalid' \
  /etc/kubernetes/manifests/kube-apiserver.yaml

# The migration changed the node identity. The kubelet certificate still
# belongs to the original node name, so registration fails.
docker exec "$CP" test -f /var/lib/kubelet/kubeadm-flags.env
docker exec "$CP" cp /var/lib/kubelet/kubeadm-flags.env /root/kubeadm-flags.env.cka-orig
docker exec "$CP" bash -c '
  set -euo pipefail
  hostnamectl set-hostname node-migrated || hostname node-migrated
  if ! grep -q -- "--hostname-override=node-migrated" /var/lib/kubelet/kubeadm-flags.env; then
    sed -i "s|\"$| --hostname-override=node-migrated\"|" /var/lib/kubelet/kubeadm-flags.env
  fi
  systemctl restart kubelet
'
docker exec "$CP" grep -q -- '--hostname-override=node-migrated' \
  /var/lib/kubelet/kubeadm-flags.env
