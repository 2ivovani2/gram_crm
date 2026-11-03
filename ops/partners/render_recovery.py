"""Render a finite, emptyDir-only physical restore; never applies or creates disks."""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from render_release import validate_image


def recovery_documents(namespace: str, image: str, backup_id: str,
                       target_lsn: str, target_timeline: int) -> list[dict]:
    if not re.fullmatch(r"gramly-partners-restore-[a-z0-9-]{1,24}", namespace):
        raise ValueError("Recovery requires an isolated gramly-partners-restore-* namespace")
    validate_image(image)
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}", backup_id):
        raise ValueError("Name an exact Barman backup ID, never latest")
    if not re.fullmatch(r"[0-9A-F]{1,8}/[0-9A-F]{1,8}", target_lsn):
        raise ValueError("Specify the recorded PostgreSQL target LSN")
    if isinstance(target_timeline, bool) or not 1 <= target_timeline <= 4294967295:
        raise ValueError("Specify the recorded PostgreSQL timeline")
    labels = {"app.kubernetes.io/name": "partners-restore"}
    env = [{"name": key, "value": value} for key, value in {
        "BACKUP_ID": backup_id, "TARGET_LSN": target_lsn,
        "TARGET_TIMELINE": str(target_timeline),
        "BACKUP_SOURCE_URL": "s3://partners-backup-read/cnpg/gramly-partners",
        "S3_ENDPOINT_URL": "https://gramly-partners-s3.gramly-partners.svc.cluster.local:8443",
        "AWS_CA_BUNDLE": "/etc/partners-s3/ca.crt",
        "AWS_REQUEST_CHECKSUM_CALCULATION": "when_required",
        "AWS_EC2_METADATA_DISABLED": "true",
    }.items()]
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION"):
        env.append({"name": key, "valueFrom": {"secretKeyRef": {
            "name": "gramly-partners-restore-s3", "key": key,
        }}})
    return [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace, "labels": {
            "pod-security.kubernetes.io/enforce": "restricted",
            "pod-security.kubernetes.io/audit": "restricted",
            "gramly.tech/partners-restore": "true",
        }}},
        {"apiVersion": "v1", "kind": "ResourceQuota", "metadata": {
            "name": "no-paid-storage", "namespace": namespace,
        }, "spec": {"hard": {"persistentvolumeclaims": "0", "requests.storage": "0",
                              "pods": "1", "requests.cpu": "500m", "limits.cpu": "1",
                              "requests.memory": "512Mi", "limits.memory": "1Gi"}}},
        {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": {
            "name": "restore-isolated", "namespace": namespace,
        }, "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"], "ingress": [],
                    "egress": [
                        {"to": [{"namespaceSelector": {"matchLabels": {
                            "kubernetes.io/metadata.name": "kube-system",
                        }}}], "ports": [{"protocol": "UDP", "port": 53},
                                        {"protocol": "TCP", "port": 53}]},
                        {"to": [{"namespaceSelector": {"matchLabels": {
                            "kubernetes.io/metadata.name": "gramly-partners",
                        }}, "podSelector": {"matchLabels": {
                            "app.kubernetes.io/name": "gramly-partners-s3",
                        }}}], "ports": [{"protocol": "TCP", "port": 8443}]},
                    ]}},
        {"apiVersion": "v1", "kind": "Pod", "metadata": {
            "name": "partners-restore", "namespace": namespace, "labels": labels,
        }, "spec": {
            "restartPolicy": "Never", "activeDeadlineSeconds": 3600,
            "terminationGracePeriodSeconds": 30, "automountServiceAccountToken": False,
            "imagePullSecrets": [{"name": "gramly-partners-dockerhub"}],
            "priorityClassName": "gramly-partners-background",
            "nodeSelector": {"gramly.tech/partners-capacity": "approved"},
            "securityContext": {"runAsNonRoot": True, "runAsUser": 26, "runAsGroup": 26,
                                "fsGroup": 26, "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{"name": "restore", "image": image, "env": env,
                "command": ["python3", "/opt/recovery/rehearse.py"],
                "resources": {"requests": {"cpu": "500m", "memory": "512Mi",
                                             "ephemeral-storage": "34Gi"},
                              "limits": {"cpu": "1", "memory": "1Gi", "ephemeral-storage": "36Gi"}},
                "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]}},
                "volumeMounts": [{"name": "work", "mountPath": "/work"},
                                 {"name": "s3-ca", "mountPath": "/etc/partners-s3", "readOnly": True},
                                 {"name": "tmp", "mountPath": "/tmp"}],
                "readinessProbe": {"exec": {"command": ["python3", "/opt/recovery/rehearse.py",
                                                        "--check-ready"]},
                                   "periodSeconds": 5, "timeoutSeconds": 2},
            }],
            "volumes": [{"name": "work", "emptyDir": {"sizeLimit": "32Gi"}},
                        {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}},
                        {"name": "s3-ca", "secret": {"secretName": "gramly-partners-restore-s3",
                                                     "items": [{"key": "ca.crt", "path": "ca.crt"}]}}],
        }},
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--recovery-image", required=True)
    parser.add_argument("--backup-id", required=True)
    parser.add_argument("--target-lsn", required=True)
    parser.add_argument("--target-timeline", required=True, type=int)
    args = parser.parse_args()
    try:
        print(yaml.safe_dump_all(recovery_documents(
            args.namespace, args.recovery_image, args.backup_id, args.target_lsn, args.target_timeline,
        ), sort_keys=False))
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
