"""Reject shared Hello storage configuration before provisioning or release.

Distinct credentials are necessary but do not prove bucket ACL isolation;
active staging also needs a verified denial of access to production objects.
Explicitly retired staging must have no consumers, autoscaling or S3 credentials.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shlex
import subprocess
import sys
from urllib.parse import urlsplit

FIELDS = ("WELCOME_S3_ENDPOINT_URL", "WELCOME_S3_BUCKET_NAME",
          "WELCOME_S3_ACCESS_KEY_ID", "WELCOME_S3_SECRET_ACCESS_KEY")


def storage_config(values: dict) -> tuple[str, str, str, str]:
    fields = tuple(values[key] for key in FIELDS)
    if any(not isinstance(value, str) or not value.strip() for value in fields):
        raise ValueError("Incomplete storage configuration")
    endpoint, bucket, access_id, secret = fields
    parsed = urlsplit(endpoint)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise ValueError("Invalid S3 endpoint")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not 1 <= port <= 65535 or bucket != bucket.strip():
        raise ValueError("Invalid storage identity")
    return endpoint, bucket, access_id, secret


def decode_secret(raw: str) -> dict[str, str]:
    data = json.loads(raw)["data"]
    if not isinstance(data, dict):
        raise TypeError("Invalid peer storage configuration")
    return {key: base64.b64decode(data[key], validate=True).decode() for key in FIELDS}


def validate(candidate: dict, peer_secret: str) -> None:
    _endpoint, bucket, access_id, secret = storage_config(candidate)
    if not peer_secret.strip():
        # Permit first provisioning. Release requires both deployed contours.
        return
    _peer_endpoint, peer_bucket, peer_access, peer_key = storage_config(decode_secret(peer_secret))
    # Different hosts may be aliases for the same provider. Distinct bucket
    # names and credentials are required even when the endpoint differs.
    if bucket == peer_bucket or access_id == peer_access or secret == peer_key:
        raise ValueError("Staging and production must use distinct storage and credentials")


def retired_staging(namespace: dict, resources: list[dict], secret: dict) -> bool:
    if namespace.get("metadata", {}).get("labels", {}).get("gramly.tech/contour-state") != "retired":
        return False
    if any(key.startswith("WELCOME_S3_") for key in secret.get("data", {})):
        return False
    for item in resources:
        kind, spec, status = item["kind"], item.get("spec", {}), item.get("status", {})
        if kind in {"Deployment", "StatefulSet"}:
            if spec.get("replicas", 1) != 0:
                return False
        elif kind == "DaemonSet":
            if status.get("desiredNumberScheduled", 0) != 0:
                return False
        elif kind == "CronJob":
            if spec.get("suspend") is not True:
                return False
        elif kind == "ScaledObject":
            if item.get("metadata", {}).get("annotations", {}).get("autoscaling.keda.sh/paused-replicas") != "0":
                return False
        elif kind == "Pod":
            if status.get("phase") not in {"Succeeded", "Failed"}:
                return False
        elif kind == "Job":
            terminal = any(c.get("type") in {"Complete", "Failed"} and c.get("status") == "True"
                           for c in status.get("conditions", []))
            if status.get("active", 0) or not (terminal or spec.get("suspend") is True):
                return False
        else:
            return False  # Includes an HPA that could restart the retired API.
    return True


def validate_deployed(environment: str, kubectl_command: list[str] | None = None) -> None:
    namespaces = {"production": "gramly-welcome", "staging": "gramly-staging"}
    peer_environment = "staging" if environment == "production" else "production"

    def read(contour: str) -> str:
        return subprocess.check_output([
            *(kubectl_command or ["kubectl"]), "-n", namespaces[contour], "get", "secret",
            "gramly-welcome-runtime", "-o", "json",
        ], text=True, stderr=subprocess.DEVNULL)

    candidate = decode_secret(read(environment))
    peer = read(peer_environment)
    if environment == "production":
        command = kubectl_command or ["kubectl"]
        namespace = json.loads(subprocess.check_output([
            *command, "get", "namespace", "gramly-staging", "-o", "json",
        ], text=True, stderr=subprocess.DEVNULL))
        if namespace.get("metadata", {}).get("labels", {}).get("gramly.tech/contour-state") == "retired":
            resources = json.loads(subprocess.check_output([
                *command, "-n", "gramly-staging", "get",
                "deploy,sts,ds,cronjob,job,hpa,scaledobject,pod", "-o", "json",
            ], text=True, stderr=subprocess.DEVNULL))["items"]
            if not retired_staging(namespace, resources, json.loads(peer)):
                raise ValueError("Staging retirement is incomplete")
            storage_config(candidate)
            return
    validate(candidate, peer)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--deployed", choices=("production", "staging"))
    parser.add_argument("--kubectl-command", default="kubectl")
    args = parser.parse_args()
    try:
        if args.deployed:
            command = shlex.split(args.kubectl_command)
            if not command:
                raise ValueError("Explicit Kubernetes command required")
            validate_deployed(args.deployed, command)
        else:
            validate(os.environ, sys.stdin.read())
    except (KeyError, ValueError, TypeError, UnicodeError, OSError, subprocess.SubprocessError):
        sys.exit("Cannot verify distinct staging/production S3 configuration; no resources changed.")
