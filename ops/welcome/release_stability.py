"""Scoped Hello stability promotion. Dry-run by default; no credential/DNS changes.

Run migration, workers, database, alerts in that order. The additive schema stays
on rollback; use the printed previous images, never replay business actions.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
K = shlex.split(os.environ.get("KUBECTL_COMMAND", "kubectl"))


def kubectl(*args: str, data: Any = None) -> str:
    return subprocess.run([*K, *args], input=json.dumps(data) if data is not None else None,
                          text=True, capture_output=True, check=True).stdout.strip()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--environment", choices=("staging", "production"), required=True)
    parser.add_argument("--phase", choices=("migration", "workers", "database", "alerts"), required=True)
    parser.add_argument("--backup")
    parser.add_argument("--workloads", nargs="+", choices=("events", "notifications", "owner", "delivery", "api", "view", "crons"),
                        default=["events", "notifications", "owner", "api", "view", "crons"])
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"(?:docker.io/)?pipka2219/gramly-welcome@sha256:[0-9a-f]{64}", args.image):
        raise SystemExit("An immutable Gramly Docker Hub image is required")
    production = args.environment == "production"
    namespace = "gramly-welcome" if production else "gramly-staging"
    if args.apply:
        subprocess.run([sys.executable, str(ROOT / "infra/kubernetes/scripts/validate-welcome-storage-isolation.py"),
                        "--deployed", args.environment, "--kubectl-command", shlex.join(K)], check=True)
    if production and args.apply:
        if not args.backup:
            raise SystemExit("A completed fresh CNPG backup is required")
        backup = json.loads(kubectl("-n", "gramly-crm", "get", "backup", args.backup, "-o", "json"))
        stopped = backup.get("status", {}).get("stoppedAt", "")
        if (backup.get("spec", {}).get("cluster", {}).get("name") != "gramly-crm-postgres"
                or backup.get("status", {}).get("phase") != "completed" or not stopped
                or datetime.fromisoformat(stopped.replace("Z", "+00:00")) < datetime.now(UTC) - timedelta(hours=6)):
            raise SystemExit("Backup must be completed and less than six hours old")
    if args.phase == "migration":
        rendered = kubectl("kustomize", str(ROOT / f"infra/kubernetes/overlays/{args.environment}/welcome-migrations"))
        job = next(item for item in yaml.safe_load_all(rendered) if item and item["kind"] == "Job")
        job["metadata"]["name"] = f"welcome-stability-{args.image[-12:]}"
        job["spec"]["template"]["spec"]["containers"][0]["image"] = args.image
        print(f"Migration {job['metadata']['name']} in {namespace}", flush=True)
        if args.apply:
            print(kubectl("apply", "-f", "-", data=job), flush=True)
            print(kubectl("-n", namespace, "wait", "job/" + job["metadata"]["name"],
                          "--for=condition=Complete", "--timeout=10m"), flush=True)
    elif args.phase == "workers":
        workloads = json.loads(kubectl("-n", namespace, "get", "deployments", "-o", "json"))["items"]
        by_name = {item["metadata"]["name"]: item for item in workloads}
        suffix = "" if production else "-staging"
        # Notifications understand cleanup jobs before owner callbacks enqueue them.
        for base in ("gramly-welcome-worker-events", "gramly-welcome-worker-notifications",
                     "gramly-welcome-worker-owner", "gramly-welcome-worker-delivery", "gramly-welcome-api", "gramly-welcome-worker-view"):
            if base.rsplit("-", 1)[1] not in args.workloads:
                continue
            name = base + suffix
            if name not in by_name:
                continue
            containers = by_name[name]["spec"]["template"]["spec"]["containers"]
            print(json.dumps({"deployment": name, "previous": [(c["name"], c["image"]) for c in containers],
                              "next": args.image}), flush=True)
            if args.apply:
                patch = {"spec": {"template": {"spec": {"containers": [
                    {"name": c["name"], "image": args.image} for c in containers
                ]}}}}
                print(kubectl("-n", namespace, "patch", "deployment", name, "--type=strategic", "-p", json.dumps(patch)), flush=True)
                print(kubectl("-n", namespace, "rollout", "status", f"deployment/{name}", "--timeout=5m"), flush=True)
        crons = json.loads(kubectl("-n", namespace, "get", "cronjobs", "-o", "json"))["items"]
        for cron in crons:
            if "crons" not in args.workloads:
                break
            name = cron["metadata"]["name"]
            if name not in {base + suffix for base in ("gramly-view-collector", "gramly-view-monitor", "gramly-welcome-maintenance")}:
                continue
            containers = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
            print(json.dumps({"cronjob": name, "previous": [(c["name"], c["image"]) for c in containers], "next": args.image}), flush=True)
            if args.apply:
                patch = {"spec": {"jobTemplate": {"spec": {"template": {"spec": {"containers": [
                    {"name": c["name"], "image": args.image} for c in containers
                ]}}}}}}
                print(kubectl("-n", namespace, "patch", "cronjob", name, "--type=strategic", "-p", json.dumps(patch)), flush=True)
    elif args.phase == "database":
        if not production:
            raise SystemExit("Shared CNPG resources may only be changed in the production phase")
        cluster = json.loads(kubectl("-n", "gramly-crm", "get", "cluster", "gramly-crm-postgres", "-o", "json"))
        resources = cluster["spec"]["resources"]
        print(json.dumps({"previous_resources": resources, "next_cpu": {"request": "500m", "limit": "2"}}), flush=True)
        if args.apply:
            patch = {"spec": {"resources": {"requests": {"cpu": "500m"}, "limits": {"cpu": "2"}}}}
            print(kubectl("-n", "gramly-crm", "patch", "cluster", "gramly-crm-postgres", "--type=merge", "-p", json.dumps(patch)), flush=True)
            print("Wait for CNPG's sequential update and verify primary/replica before continuing.", flush=True)
    elif args.phase == "alerts":
        if not production:
            raise SystemExit("Shared monitoring may only be changed in the production phase")
        if args.apply:
            print(kubectl("apply", "-f", str(ROOT / "infra/kubernetes/apps/observability/gramly-welcome-alerts.yaml")), flush=True)
        print("Verify gramly.welcome rule groups actually loaded in Prometheus.", flush=True)


if __name__ == "__main__":
    main()
