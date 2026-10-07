#!/usr/bin/env python3
"""Explicit seed / verify / enable / disable gates for a completed immutable release.

Each invocation starts one bounded Job using the existing maintenance budget.
Repeat seed until complete, then verify until complete; enable is always separate.
No queue workers, Telegram calls, image/resource/replica mutations or key rotation.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import pathlib
import re
import subprocess
import time
import uuid
from datetime import UTC, datetime, timedelta

ROOT = pathlib.Path(__file__).resolve().parents[3]
AFFECTED = {
    "gramly-welcome-api",
    "gramly-welcome-web",
    "gramly-welcome-worker-notifications",
    "gramly-welcome-worker-events",
    "gramly-welcome-worker-owner",
    "gramly-welcome-worker-delivery",
    "gramly-welcome-worker-delivery-relay",
    "gramly-welcome-worker-interactive",
    "gramly-welcome-worker-bulk",
    "gramly-welcome-worker-view",
}
REQUIRED = {
    "gramly-welcome-api",
    "gramly-welcome-web",
    "gramly-welcome-worker-notifications",
    "gramly-welcome-worker-events",
    "gramly-welcome-worker-owner",
}
NS = "gramly-welcome"
CRON = "gramly-welcome-maintenance"


def restore_proof(path: pathlib.Path) -> dict:
    raw = path.read_bytes()
    content = raw.decode()
    assert "Restore drill passed." in content
    schema = re.search(
        r"^Restored Hello schema matches source: ([a-zA-Z0-9_]+)$",
        content,
        re.MULTILINE,
    )
    assert schema and f"hello_schema={schema[1]}" in content
    for field in (
        "hello_inbox_has_rows",
        "hello_contacts_has_rows",
        "hello_flows_has_rows",
        "hello_operations_has_rows",
        "hello_reference_constraints_validated",
    ):
        assert f"{field}=true" in content
    metadata = json.loads(content.splitlines()[0])
    completed = datetime.fromisoformat(metadata["completed_at"].replace("Z", "+00:00"))
    assert timedelta(0) <= datetime.now(UTC) - completed <= timedelta(days=7), (
        "Restore backup proof too old"
    )
    return {
        "passed": True,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "schema": schema[1],
        "backup_name": metadata["name"],
        "backup_completed_at": metadata["completed_at"],
        "validated_at": datetime.now(UTC).isoformat(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("seed", "verify", "enable", "disable"))
    parser.add_argument("--revision", required=True)
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument(
        "--release-record",
        type=pathlib.Path,
        default=pathlib.Path("/private/tmp/gramly-retention-release-production.json"),
    )
    parser.add_argument("--restore-proof", type=pathlib.Path)
    args = parser.parse_args()
    assert re.fullmatch(r"[0-9a-f]{40}", args.revision)
    release = json.loads(args.release_record.read_text())
    assert release.get("complete") is True and release["mode"] == "production"
    assert release["source_revision"] == args.revision
    backend = release["images"]["backend"]["reference"]
    web = release["images"]["web"]["reference"]
    assert "@sha256:" in backend and "@sha256:" in web
    assert release["images"]["backend"]["private_verified"]
    assert release["images"]["web"]["private_verified"]
    program = subprocess.check_output(
        ["git", "show", args.revision + ":ops/welcome/retention_release_gates.py"],
        cwd=ROOT,
        text=True,
    )
    proof = (
        restore_proof(args.restore_proof)
        if args.mode == "verify" and args.restore_proof
        else {}
    )
    assert args.mode != "verify" or proof, (
        "verify requires the successful isolated restore log"
    )
    kube = ["kubectl", "--kubeconfig", args.kubeconfig]

    def call(arguments, payload=None, timeout=60):
        result = subprocess.run(
            kube + arguments,
            input=payload,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if result.returncode:
            raise RuntimeError("kubectl operation failed; raw output withheld")
        return result.stdout

    def get(kind, name):
        return json.loads(call(["-n", NS, "get", kind, name, "-o", "json"]))

    context = call(["config", "current-context"]).strip()
    assert context == "admin@vke-79dd127e-498c-4250-a75a-eb8f85778d0b", (
        "Unexpected cluster context"
    )
    # Fences include zero-replica variants and terminating old pods. No registry
    # seeding is allowed while an older bot-deletion/contact writer can run.
    deployments = json.loads(call(["-n", NS, "get", "deployments", "-o", "json"]))[
        "items"
    ]
    pods = json.loads(call(["-n", NS, "get", "pods", "-o", "json"]))["items"]
    names = {deployment["metadata"]["name"] for deployment in deployments}
    assert REQUIRED <= names
    for deployment in deployments:
        name = deployment["metadata"]["name"]
        if name not in AFFECTED:
            continue
        expected = web if name == "gramly-welcome-web" else backend
        containers = deployment["spec"]["template"]["spec"]["containers"]
        assert len(containers) == 1 and containers[0]["image"] == expected
        status = deployment.get("status", {})
        assert (
            status.get("observedGeneration", 0) >= deployment["metadata"]["generation"]
        )
        replicas = deployment["spec"].get("replicas", 1)
        assert (
            status.get("updatedReplicas", 0) == replicas
            and status.get("readyReplicas", 0) >= replicas
        )
        selector = deployment["spec"]["selector"]["matchLabels"]
        selected = [pod for pod in pods if all(
            pod["metadata"].get("labels", {}).get(key) == value
            for key, value in selector.items()
        )]
        assert all(
            all(
                container["image"] == expected
                for container in pod["spec"]["containers"]
            )
            for pod in selected
            if pod.get("status", {}).get("phase") not in {"Succeeded", "Failed"}
        ), "An old contact writer is still alive"
    cron = get("cronjob", CRON)
    template = cron["spec"]["jobTemplate"]
    container = template["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == backend
    assert (
        cron["spec"]["concurrencyPolicy"] == "Forbid"
        and cron["spec"]["schedule"] == "*/5 * * * *"
    )
    assert (
        template["spec"]["activeDeadlineSeconds"] == 60
        and template["spec"]["backoffLimit"] == 0
    )
    env = {item["name"]: item for item in container.get("env", [])}
    assert env["WELCOME_DATABASE_URL"]["valueFrom"]["secretKeyRef"] == {
        "name": "gramly-welcome-runtime",
        "key": "WELCOME_OWNER_DATABASE_URL",
    }
    assert (
        env["WELCOME_DATABASE_POOL_SIZE"]["value"] == "1"
        and env["WELCOME_DATABASE_MAX_OVERFLOW"]["value"] == "0"
    )
    resources = container["resources"]
    assert resources == {
        "requests": {"cpu": "50m", "memory": "64Mi"},
        "limits": {"cpu": "500m", "memory": "256Mi"},
    }
    initial_suspended = bool(cron["spec"].get("suspend", False))

    def suspend(value):
        current = get("cronjob", CRON)
        assert (
            current["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0][
                "image"
            ]
            == backend
        )
        patch = [
            {
                "op": "test",
                "path": "/metadata/resourceVersion",
                "value": current["metadata"]["resourceVersion"],
            },
            {"op": "test", "path": "/spec", "value": current["spec"]},
            {"op": "add", "path": "/spec/suspend", "value": value},
        ]
        call(
            [
                "-n",
                NS,
                "patch",
                "cronjob",
                CRON,
                "--type=json",
                "--patch-file=/dev/stdin",
            ],
            json.dumps(patch),
        )

    name = f"gramly-retention-{args.mode}-{args.revision[:8]}-{uuid.uuid4().hex[:6]}"
    record = {
        "mode": args.mode,
        "source_revision": args.revision,
        "started_at": datetime.now(UTC).isoformat(),
        "job": name,
        "maintenance_was_suspended": initial_suspended,
        "complete": False,
    }
    record_path = pathlib.Path("/private/tmp") / (name + ".json")

    def save():
        record_path.write_text(json.dumps(record, indent=2) + "\n")
        record_path.chmod(0o600)

    save()
    suspend(True)
    job_submission_attempted = False
    try:
        deadline = time.monotonic() + 65
        while get("cronjob", CRON).get("status", {}).get("active"):
            if time.monotonic() >= deadline:
                raise RuntimeError("Existing maintenance is still active")
            time.sleep(3)
        # Re-read after suspension to preserve the immutable maintenance template.
        job = copy.deepcopy(get("cronjob", CRON)["spec"]["jobTemplate"])
        job.update(
            apiVersion="batch/v1", kind="Job", metadata={"name": name, "namespace": NS}
        )
        job["spec"].update(
            activeDeadlineSeconds=60, backoffLimit=0, ttlSecondsAfterFinished=86400
        )
        container = job["spec"]["template"]["spec"]["containers"][0]
        container["command"] = ["python", "-c", program]
        container["env"] = [
            item
            for item in container.get("env", [])
            if not item["name"].startswith("RETENTION_")
        ]
        container["env"] += [
            {"name": "RETENTION_GATE_MODE", "value": args.mode},
            {"name": "RETENTION_GATE_REVISION", "value": args.revision},
            {"name": "RETENTION_RESTORE_PROOF", "value": json.dumps(proof)},
        ]
        call(["apply", "--dry-run=server", "-f", "-"], json.dumps(job))
        job_submission_attempted = True
        call(["apply", "-f", "-"], json.dumps(job))
        deadline = time.monotonic() + 80
        while time.monotonic() < deadline:
            status = get("job", name).get("status", {})
            conditions = {
                item["type"]
                for item in status.get("conditions", [])
                if item.get("status") == "True"
            }
            if "Complete" in conditions:
                break
            if conditions & {"Failed", "FailureTarget"}:
                raise RuntimeError(
                    "Bounded retention gate failed; cleanup remains at its prior explicit state"
                )
            time.sleep(3)
        else:
            raise RuntimeError("Bounded retention gate timed out")
        summary = json.loads(call(["-n", NS, "logs", "job/" + name, "--tail=1"]))
        assert (
            summary["mode"] == args.mode and summary["source_revision"] == args.revision
        )
        record.update(
            complete=True, summary=summary, completed_at=datetime.now(UTC).isoformat()
        )
        save()
        print(json.dumps(summary))
    finally:
        # A timeout/failure must not restart the Cron while the manual Job runs.
        try:
            status = (
                get("job", name).get("status", {}) if job_submission_attempted else {}
            )
            if job_submission_attempted and not any(
                item.get("status") == "True" and item["type"] in {"Complete", "Failed"}
                for item in status.get("conditions", [])
            ):
                record["maintenance_left_suspended"] = True
            else:
                suspend(initial_suspended)
                record["maintenance_restored"] = True
        except Exception:  # noqa: BLE001 - an unknown Job outcome must fail closed
            record["maintenance_left_suspended"] = True
        save()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - keep credentials/raw SQL out of output
        print(
            json.dumps({"failed": True, "error_type": type(exc).__name__}), flush=True
        )
        raise SystemExit(1) from None
