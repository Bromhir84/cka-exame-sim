# Repair a migrated control-plane node

This cluster is a single node. That node is both the control plane and the worker.

The node was migrated. It used to use an external etcd. It now has an in-cluster etcd. `kubectl` cannot talk to the cluster, and kubelet reports that the node is not registered.

Restore the cluster so that:

- The API server is reachable and uses the in-cluster etcd
- The node is `Ready` under its original name
- The `web` Deployment in namespace `migrated` has 1 Ready replica

The control-plane container is `${CLUSTER_NAME}-control-plane`. You can `docker exec` into it. `CLUSTER_NAME` is set in your shell.

Do not recreate the cluster.
