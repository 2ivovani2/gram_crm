"""Render a disposable, loopback-only load pod pinned to an existing node.

No application credentials, routes, persistent volumes or autoscaling objects.
The operator collects the load log/report and optional pg_dump, then removes
this namespace and its PriorityClass. Registry authentication is used only by
the kubelet. Dependency containers stay available for forensics.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

POSTGRES = "postgres:16-bookworm@sha256:efedf3595f1d6f415c08568ba171029bf54052e754cc9f030e3f2412b21f3d67"
VALKEY = "valkey/valkey:8-alpine@sha256:081c2f5cb575efc901aa80ff9cdbd1ec6a301682fd35e1ebb4b0990a4a4a8507"


def manifests(image: str, node: str, namespace: str, seconds: int = 3600, burst_seconds: int = 600) -> dict:
    if not re.fullmatch(r"(?:docker\.io/)?pipka2219/gramly-welcome@sha256:[a-f0-9]{64}", image):
        raise ValueError("Immutable private Hello image required")
    if not re.fullmatch(r"gramly-hello-load-[a-z0-9-]{1,32}", namespace):
        raise ValueError("Disposable Hello load namespace required")
    if not re.fullmatch(r"gramly-cluster-manage-[a-z0-9-]+", node):
        raise ValueError("Explicit existing Gramly node required")
    if not 30 <= seconds <= 3600 or not 10 <= burst_seconds <= 600:
        raise ValueError("Bounded workload duration required")
    script = Path(__file__).with_name("chain_load_test.py").read_text()
    database = "postgresql+asyncpg://gramly_test@127.0.0.1:55439/gramly_chain_load_test"
    security = {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]}}
    app_command = f"""python - <<'PY'
import asyncio
import asyncpg
async def ready():
    for _ in range(120):
        try:
            conn = await asyncpg.connect('postgresql://gramly_test@127.0.0.1:55439/gramly_chain_load_test', timeout=2)
            await conn.close()
            return
        except (OSError, asyncpg.PostgresError):
            await asyncio.sleep(1)
    raise RuntimeError('Isolated PostgreSQL did not become ready')
asyncio.run(ready())
PY
alembic upgrade head
python /app/ops/welcome/chain_load_test.py --database-url '{database}' \\
  --seconds {seconds} --burst-seconds {burst_seconds} \\
  --delivery-replicas 4 --delivery-pool-size 4 --valkey-pause-mode commands \\
  --report /tmp/chain-load-result.json
"""
    containers = [
        {"name": "postgres", "image": POSTGRES, "securityContext": {**security, "runAsUser": 999},
         "args": ["postgres", "-p", "55439", "-c", "listen_addresses=127.0.0.1",
                  "-c", "shared_buffers=128MB", "-c", "max_connections=100"],
         "env": [{"name": key, "value": value} for key, value in {
             "POSTGRES_USER": "gramly_test", "POSTGRES_DB": "gramly_chain_load_test",
             "POSTGRES_HOST_AUTH_METHOD": "trust", "PGDATA": "/var/lib/postgresql/data/pgdata",
         }.items()],
         "resources": {"requests": {"cpu": "200m", "memory": "192Mi"},
                       "limits": {"cpu": "600m", "memory": "384Mi"}},
         "volumeMounts": [{"name": "postgres", "mountPath": "/var/lib/postgresql/data"},
                          {"name": "postgres-socket", "mountPath": "/var/run/postgresql"},
                          {"name": "postgres-tmp", "mountPath": "/tmp"}]},
        {"name": "valkey", "image": VALKEY, "securityContext": security,
         "command": ["valkey-server"],
         "args": ["--bind", "127.0.0.1", "--port", "15551", "--save", "", "--appendonly", "no",
                  "--maxmemory", "96mb", "--maxmemory-policy", "noeviction"],
         "resources": {"requests": {"cpu": "25m", "memory": "64Mi"},
                       "limits": {"cpu": "100m", "memory": "128Mi"}},
         "volumeMounts": [{"name": "valkey", "mountPath": "/data"}]},
        {"name": "load", "image": image, "securityContext": security,
         "command": ["/bin/sh", "-ec", app_command],
         "env": [{"name": "WELCOME_DATABASE_URL", "value": database}],
         "resources": {"requests": {"cpu": "500m", "memory": "512Mi"},
                       "limits": {"cpu": "2200m", "memory": "2Gi"}},
         "volumeMounts": [{"name": "script", "mountPath": "/app/ops/welcome", "readOnly": True},
                          {"name": "load-tmp", "mountPath": "/tmp"}]},
    ]
    return {"apiVersion": "v1", "kind": "List", "items": [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace,
            "labels": {"gramly.tech/purpose": "isolated-load", "pod-security.kubernetes.io/enforce": "restricted"}}},
        {"apiVersion": "scheduling.k8s.io/v1", "kind": "PriorityClass",
         "metadata": {"name": namespace}, "value": -1000, "globalDefault": False,
         "preemptionPolicy": "Never", "description": "Disposable Hello load; never preempt application pods."},
        {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
         "metadata": {"name": "deny-all", "namespace": namespace},
         "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"], "ingress": [], "egress": []}},
        {"apiVersion": "v1", "kind": "ResourceQuota", "metadata": {"name": "stand", "namespace": namespace},
         "spec": {"hard": {"pods": "1", "requests.cpu": "1", "limits.cpu": "3", "requests.memory": "1Gi",
                           "limits.memory": "3Gi", "persistentvolumeclaims": "0", "services": "0"}}},
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "load-script", "namespace": namespace},
         "data": {"chain_load_test.py": script}},
        {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "chain-load", "namespace": namespace},
         "spec": {"nodeName": node, "restartPolicy": "Never", "activeDeadlineSeconds": seconds + burst_seconds + 900,
             "priorityClassName": namespace, "automountServiceAccountToken": False,
             "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001,
                                 "fsGroup": 10001, "seccompProfile": {"type": "RuntimeDefault"}},
             "imagePullSecrets": [{"name": "gramly-load-registry"}], "containers": containers,
             "volumes": [{"name": "script", "configMap": {"name": "load-script"}},
                 *[{"name": name, "emptyDir": {"sizeLimit": size}} for name, size in (
                     ("postgres", "4Gi"), ("postgres-socket", "16Mi"), ("postgres-tmp", "64Mi"),
                     ("valkey", "16Mi"), ("load-tmp", "64Mi"))]]}},
    ]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--node", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--seconds", type=int, default=3600)
    parser.add_argument("--burst-seconds", type=int, default=600)
    args = parser.parse_args()
    print(json.dumps(manifests(args.image, args.node, args.namespace, args.seconds, args.burst_seconds)))
