"""Render an isolated immutable release. Never contacts or mutates Kubernetes."""
from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
IMAGE = re.compile(r"docker\.io/[a-z0-9][a-z0-9_.-]*/[a-z0-9][a-z0-9_.-]*@sha256:[a-f0-9]{64}\Z")


def validate_image(value: str) -> str:
    if not IMAGE.fullmatch(value):
        raise ValueError("Use an explicit docker.io/account/repository@sha256:digest image")
    return value


def validate_gates(gates: dict, api_image: str, web_image: str) -> None:
    for key in ("green_ci", "staging_passed", "backup_restore_passed", "failure_tests_passed",
                "capacity_cost_approved", "joint_load_passed"):
        if gates.get(key) is not True:
            raise ValueError(f"Production gate not passed: {key}")
    if gates.get("api_image") != api_image or gates.get("web_image") != web_image:
        raise ValueError("Gate evidence must name these exact immutable images")
    limits = {"owner_p95_seconds": 5, "urgent_p95_seconds": 5, "urgent_p99_seconds": 15,
              "webhook_p99_seconds": 0.25, "lost_committed_events": 0, "new_expired_greetings": 0}
    for name, maximum in limits.items():
        value = gates.get("hello_slo", {}).get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"Missing measured Hello SLO: {name}")
        if not math.isfinite(value) or value < 0 or value > maximum:
            raise ValueError(f"Hello SLO not passed: {name}")
    if not gates.get("evidence_url"):
        raise ValueError("Include the CI/staging evidence URL or reviewable report path")


def render(environment: str, api_image: str, web_image: str, *, shared_pilot_cluster: bool = False) -> list[dict]:
    if environment == "staging" and not shared_pilot_cluster:
        raise ValueError("Staging requires --shared-pilot-cluster; extra paid database volumes are not approved")
    validate_image(api_image)
    validate_image(web_image)
    raw = subprocess.check_output(
        ["kubectl", "kustomize", str(ROOT / "infra/kubernetes/apps/partners")], text=True,
    )
    if environment == "staging":
        raw = raw.replace("gramly-partners", "gramly-partners-staging")
        raw = raw.replace("partners.gramly.tech", "partners-staging.gramly.tech")
        raw = raw.replace("partners-gramly-tech-tls", "partners-staging-gramly-tech-tls")
        # Names in shared namespaces must not replace production policy/rule objects.
        raw = raw.replace("name: welcome-web-to-partners\n", "name: welcome-web-to-partners-staging\n")
        raw = raw.replace("name: welcome-registry-from-partners\n", "name: welcome-registry-from-partners-staging\n")
        raw = raw.replace("name: welcome-billing-to-partners-payments\n", "name: welcome-billing-to-partners-payments-staging\n")
    docs = [d for d in yaml.safe_load_all(raw) if d]
    if environment == "staging":
        docs = [d for d in docs if d["kind"] not in {"Cluster", "ObjectStore", "ScheduledBackup"}
                and d["metadata"].get("labels", {}).get("app.kubernetes.io/component") != "s3-broker"]
    for doc in docs:
        if doc["kind"] == "Deployment":
            if environment == "staging":
                doc["spec"]["template"]["spec"]["priorityClassName"] = "gramly-partners-staging-background"
            for container in doc["spec"]["template"]["spec"]["containers"]:
                if container["name"] in {"api", "worker", "web"}:
                    container["image"] = web_image if container["name"] == "web" else api_image
        if (doc["kind"] == "ConfigMap" and "PARTNERS_DATABASE_POOL_SIZE" in doc.get("data", {})
                and environment == "staging"):
            base = "http://partners-dependency-stub.gramly-partners-staging.svc.cluster.local:8080"
            doc["data"]["PARTNERS_HELLO_REGISTRY_URL"] = base + "/registry"
            doc["data"]["PARTNERS_HELLO_PRESSURE_URL"] = base + "/pressure"
            doc["data"]["PARTNERS_TELEGRAM_API_BASE_URL"] = base + "/telegram"
            doc["data"]["PARTNERS_PUBLIC_REGISTRATION_ENABLED"] = "false"
            doc["data"]["PARTNERS_SUPER_ADMIN_SSO_GROUPS"] = "[]"
            doc["data"]["PARTNERS_S3_ENDPOINT_URL"] = "https://gramly-partners-s3.gramly-partners.svc.cluster.local:8443"
        if environment == "staging" and doc["kind"] == "ResourceQuota":
            doc["spec"]["hard"]["requests.storage"] = "0"
            doc["spec"]["hard"]["persistentvolumeclaims"] = "0"
    namespace = "gramly-partners" + ("-staging" if environment == "staging" else "")
    migration = {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"name": "partners-migrate-" + api_image.rsplit(":", 1)[1][:12], "namespace": namespace},
        "spec": {"backoffLimit": 0, "activeDeadlineSeconds": 300, "ttlSecondsAfterFinished": 86400,
                 "template": {"metadata": {"labels": {"app.kubernetes.io/part-of": namespace,
                                                       "app.kubernetes.io/name": namespace + "-migrate"}},
                              "spec": {"restartPolicy": "Never", "automountServiceAccountToken": False,
                                       "imagePullSecrets": [{"name": namespace + "-dockerhub"}],
                                       "priorityClassName": namespace + "-background",
                                       "nodeSelector": {"gramly.tech/partners-capacity": "approved"},
                                       "securityContext": {"runAsNonRoot": True, "runAsUser": 10001,
                                                           "seccompProfile": {"type": "RuntimeDefault"}},
                                       "containers": [{"name": "migrate", "image": api_image,
                                                       "command": ["alembic", "upgrade", "head"],
                                                       "securityContext": {"allowPrivilegeEscalation": False,
                                                                           "capabilities": {"drop": ["ALL"]}},
                                                       "envFrom": [{"configMapRef": {"name": namespace + "-config"}},
                                                                   {"secretRef": {"name": namespace + "-runtime"}}],
                                                       "resources": {"requests": {"cpu": "100m", "memory": "128Mi"},
                                                                     "limits": {"cpu": "500m", "memory": "512Mi"}}}]}}},
    }
    docs.append(migration)
    if environment == "staging":
        docs.extend(staging_fixtures(api_image))
        docs.extend(shared_dependency_network_policy())
    return docs


def shared_dependency_network_policy() -> list[dict]:
    return [{"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": "partners-staging-to-pilot-db", "namespace": "gramly-partners"},
            "spec": {"podSelector": {"matchLabels": {"cnpg.io/cluster": "gramly-partners-postgres"}},
                     "policyTypes": ["Ingress"], "ingress": [{"from": [{
                         "namespaceSelector": {"matchLabels": {
                             "kubernetes.io/metadata.name": "gramly-partners-staging",
                         }}, "podSelector": {"matchLabels": {
                             "app.kubernetes.io/part-of": "gramly-partners-staging",
                         }},
                     }], "ports": [{"protocol": "TCP", "port": 5432}]}]}},
            {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
             "metadata": {"name": "partners-staging-to-pilot-db", "namespace": "gramly-partners-staging"},
             "spec": {"podSelector": {"matchLabels": {
                 "app.kubernetes.io/part-of": "gramly-partners-staging",
             }}, "policyTypes": ["Egress"], "egress": [{"to": [{
                 "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "gramly-partners"}},
                 "podSelector": {"matchLabels": {"cnpg.io/cluster": "gramly-partners-postgres"}},
             }], "ports": [{"protocol": "TCP", "port": 5432}]}]}},
            {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
             "metadata": {"name": "partners-staging-to-s3", "namespace": "gramly-partners-staging"},
             "spec": {"podSelector": {"matchExpressions": [{
                 "key": "app.kubernetes.io/name", "operator": "In",
                 "values": ["gramly-partners-staging-api", "gramly-partners-staging-worker"],
             }]}, "policyTypes": ["Egress"], "egress": [{"to": [{
                 "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "gramly-partners"}},
                 "podSelector": {"matchLabels": {"app.kubernetes.io/name": "gramly-partners-s3"}},
             }], "ports": [{"protocol": "TCP", "port": 8443}]}]}}]


def staging_fixtures(api_image: str) -> list[dict]:
    namespace = "gramly-partners-staging"
    name = "partners-dependency-stub"
    selector = {"app.kubernetes.io/name": name}
    return [
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": namespace},
         "data": {"dependency_stub.py": (ROOT / "ops/partners/dependency_stub.py").read_text()}},
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": namespace},
         "spec": {"replicas": 1, "selector": {"matchLabels": selector}, "template": {
             "metadata": {"labels": selector}, "spec": {
                 "automountServiceAccountToken": False, "priorityClassName": namespace + "-background",
                 "imagePullSecrets": [{"name": namespace + "-dockerhub"}],
                 "nodeSelector": {"gramly.tech/partners-capacity": "approved"},
                 "securityContext": {"runAsNonRoot": True, "runAsUser": 10001,
                                     "seccompProfile": {"type": "RuntimeDefault"}},
                 "containers": [{"name": "fixture", "image": api_image,
                                 "command": ["python", "/fixtures/dependency_stub.py"],
                                 "ports": [{"name": "http", "containerPort": 8080}],
                                 "securityContext": {"allowPrivilegeEscalation": False,
                                                     "readOnlyRootFilesystem": True,
                                                     "capabilities": {"drop": ["ALL"]}},
                                 "readinessProbe": {"httpGet": {"path": "/health", "port": "http"}},
                                 "resources": {"requests": {"cpu": "25m", "memory": "32Mi"},
                                               "limits": {"cpu": "200m", "memory": "128Mi"}},
                                 "volumeMounts": [{"name": "fixture", "mountPath": "/fixtures",
                                                   "readOnly": True}]}],
                 "volumes": [{"name": "fixture", "configMap": {"name": name}}],
             },
         }}},
        {"apiVersion": "v1", "kind": "Service", "metadata": {"name": name, "namespace": namespace},
         "spec": {"selector": selector, "ports": [{"name": "http", "port": 8080, "targetPort": "http"}]}},
        {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
         "metadata": {"name": "partners-fixture-only", "namespace": namespace},
         "spec": {"podSelector": {"matchLabels": selector}, "policyTypes": ["Ingress", "Egress"], "egress": [],
                  "ingress": [{"from": [{"podSelector": {"matchLabels": {
                      "app.kubernetes.io/part-of": namespace,
                  }}}], "ports": [{"protocol": "TCP", "port": 8080}]}]}},
        {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
         "metadata": {"name": "partners-to-fixture", "namespace": namespace},
         "spec": {"podSelector": {"matchLabels": {"app.kubernetes.io/part-of": namespace}},
                  "policyTypes": ["Egress"], "egress": [{"to": [{"podSelector": {"matchLabels": selector}}],
                                                        "ports": [{"protocol": "TCP", "port": 8080}]}]}},
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", choices=("staging", "production"), required=True)
    parser.add_argument("--api-image", required=True)
    parser.add_argument("--web-image", required=True)
    parser.add_argument("--gates", type=Path)
    parser.add_argument("--shared-pilot-cluster", action="store_true",
                        help="Staging uses its separate database/role on the approved Partners CNPG pair; no PVC")
    args = parser.parse_args()
    try:
        if args.environment == "production":
            if args.gates is None:
                raise ValueError("Production requires an explicit --gates evidence file")
            validate_gates(json.loads(args.gates.read_text()), args.api_image, args.web_image)
        print(yaml.safe_dump_all(render(args.environment, args.api_image, args.web_image,
                                       shared_pilot_cluster=args.shared_pilot_cluster), sort_keys=False))
    except (TypeError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
