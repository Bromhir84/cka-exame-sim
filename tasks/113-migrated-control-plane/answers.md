## Goal
Bring the migrated single node back: local etcd, original node name, and `migrated/web` Ready.

## Investigate
```bash
echo "$CLUSTER_NAME"
kubectl get nodes
docker exec "${CLUSTER_NAME}-control-plane" journalctl -u kubelet -n 80 --no-pager
docker exec "${CLUSTER_NAME}-control-plane" grep etcd-servers /etc/kubernetes/manifests/kube-apiserver.yaml
docker exec "${CLUSTER_NAME}-control-plane" hostname
docker exec "${CLUSTER_NAME}-control-plane" cat /var/lib/kubelet/kubeadm-flags.env
```

## Fix
```bash
CP="${CLUSTER_NAME}-control-plane"

docker exec "$CP" sed -i \
  's|--etcd-servers=https://etcd.external.cka.invalid:2379|--etcd-servers=https://127.0.0.1:2379|' \
  /etc/kubernetes/manifests/kube-apiserver.yaml

docker exec "$CP" hostnamectl set-hostname "$CP"
docker exec "$CP" sed -i 's| --hostname-override=node-migrated||' /var/lib/kubelet/kubeadm-flags.env
docker exec "$CP" systemctl restart kubelet

# The API server static pod restarts after the manifest change.
kubectl get --raw /healthz
kubectl get nodes
kubectl -n migrated rollout status deploy/web
```

## Verify
```bash
kubectl get nodes
kubectl -n migrated get deploy web
docker exec "${CLUSTER_NAME}-control-plane" grep etcd-servers /etc/kubernetes/manifests/kube-apiserver.yaml
```
