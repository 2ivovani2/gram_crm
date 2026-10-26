from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "infra/kubernetes/scripts/validate-welcome-storage-isolation.py"
spec = importlib.util.spec_from_file_location("storage_isolation", SCRIPT)
assert spec is not None and spec.loader is not None
isolation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(isolation)


def config(contour: str) -> dict[str, str]:
    return {"WELCOME_S3_ENDPOINT_URL": "https://s3.example", "WELCOME_S3_BUCKET_NAME": f"{contour}-media",
            "WELCOME_S3_ACCESS_KEY_ID": f"{contour}-access", "WELCOME_S3_SECRET_ACCESS_KEY": f"{contour}-secret"}


def secret(values: dict[str, str]) -> str:
    return json.dumps({"data": {key: base64.b64encode(value.encode()).decode() for key, value in values.items()}})


@pytest.mark.parametrize("field", isolation.FIELDS[1:])
@pytest.mark.parametrize("endpoint", ["https://s3.example", "https://S3.EXAMPLE.:443/", "https://other-provider.example"])
def test_shared_bucket_or_credential_rejected_independently_of_endpoint(field: str, endpoint: str) -> None:
    candidate, peer = config("stage"), config("prod")
    candidate[field] = peer[field]
    candidate["WELCOME_S3_ENDPOINT_URL"] = endpoint
    with pytest.raises(ValueError, match="distinct"):
        isolation.validate(candidate, secret(peer))


def test_distinct_storage_control_and_first_bootstrap() -> None:
    isolation.validate(config("stage"), secret(config("prod")))
    isolation.validate(config("prod"), secret(config("stage")))
    isolation.validate(config("stage"), "")


@pytest.mark.parametrize("environment", ["staging", "production"])
@pytest.mark.parametrize("unsafe", [False, True])
def test_release_rechecks_deployed_credentials(
    monkeypatch: pytest.MonkeyPatch, environment: str, unsafe: bool,
) -> None:
    values = {"gramly-staging": config("stage"), "gramly-welcome": config("prod")}
    if unsafe:
        values["gramly-staging"]["WELCOME_S3_ACCESS_KEY_ID"] = values["gramly-welcome"]["WELCOME_S3_ACCESS_KEY_ID"]
    calls: list[list[str]] = []

    def read(args: list[str], **_kwargs: object) -> str:
        calls.append(args)
        if args == ["kubectl", "get", "namespace", "gramly-staging", "-o", "json"]:
            return json.dumps({"metadata": {"labels": {"gramly.tech/contour-state": "active"}}})
        assert args[0:2] == ["kubectl", "-n"]
        assert args[3:] == ["get", "secret", "gramly-welcome-runtime", "-o", "json"]
        return secret(values[args[2]])

    monkeypatch.setattr(isolation.subprocess, "check_output", read)
    if unsafe:
        with pytest.raises(ValueError, match="distinct"):
            isolation.validate_deployed(environment)
    else:
        isolation.validate_deployed(environment)
    namespaces = {"staging": "gramly-staging", "production": "gramly-welcome"}
    peer = "production" if environment == "staging" else "staging"
    expected = [["kubectl", "-n", namespaces[contour], "get", "secret", "gramly-welcome-runtime", "-o", "json"]
                for contour in (environment, peer)]
    if environment == "production":
        expected.append(["kubectl", "get", "namespace", "gramly-staging", "-o", "json"])
    assert calls == expected


@pytest.mark.parametrize("remaining_secret,resources,allowed", [
    ({}, [{"kind": "Deployment", "spec": {"replicas": 0}}], True),
    (config("stage"), [], False),
    ({}, [{"kind": "Deployment", "spec": {"replicas": 1}}], False),
    ({}, [{"kind": "Pod", "status": {"phase": "Running"}}], False),
])
def test_production_accepts_only_verified_retired_staging(
    monkeypatch: pytest.MonkeyPatch, remaining_secret: dict[str, str], resources: list[dict[str, object]],
    allowed: bool,
) -> None:
    calls: list[list[str]] = []
    responses = {
        ("-n", "gramly-welcome", "get", "secret", "gramly-welcome-runtime", "-o", "json"): secret(config("prod")),
        ("-n", "gramly-staging", "get", "secret", "gramly-welcome-runtime", "-o", "json"): secret(remaining_secret),
        ("get", "namespace", "gramly-staging", "-o", "json"): json.dumps({
            "metadata": {"labels": {"gramly.tech/contour-state": "retired"}},
        }),
        ("-n", "gramly-staging", "get", "deploy,sts,ds,cronjob,job,hpa,scaledobject,pod", "-o", "json"):
            json.dumps({"items": resources}),
    }

    def read(args: list[str], **_kwargs: object) -> str:
        calls.append(args)
        assert args[0] == "kubectl"
        return responses[tuple(args[1:])]

    monkeypatch.setattr(isolation.subprocess, "check_output", read)
    if allowed:
        isolation.validate_deployed("production")
    else:
        with pytest.raises(ValueError, match="Staging retirement is incomplete"):
            isolation.validate_deployed("production")
    assert calls == [["kubectl", *command] for command in responses]


def test_release_requires_readable_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*_args: object, **_kwargs: object) -> str:
        raise subprocess.CalledProcessError(1, ["kubectl"])

    monkeypatch.setattr(isolation.subprocess, "check_output", unavailable)
    with pytest.raises(subprocess.CalledProcessError):
        isolation.validate_deployed("production")


@pytest.mark.parametrize("script,arguments", [
    ("release_stability.py", ["--environment", "staging", "--phase", "migration"]),
    ("release_stability.py", ["--environment", "production", "--phase", "workers"]),
    ("release_owner.py", ["--backup", "not-yet-read"]),
])
def test_sibling_apply_entrypoints_reject_shared_credentials_before_any_mutation(
    tmp_path: Path, script: str, arguments: list[str],
) -> None:
    import sys

    journal = tmp_path / "calls"
    peer = tmp_path / "peer.json"
    peer.write_text(secret(config("same")))
    wrapper = tmp_path / "kubectl-wrapper"
    wrapper.write_text('#!/bin/sh\necho "$*" >> "$TEST_CALLS"\n'
                       'if [ "$*" = "get namespace gramly-staging -o json" ]; then\n'
                       "  echo '{\"metadata\":{\"labels\":{\"gramly.tech/contour-state\":\"active\"}}}'\n"
                       'else cat "$TEST_PEER"; fi\n')
    wrapper.chmod(0o700)
    result = subprocess.run([sys.executable, str(SCRIPT.parents[3] / "ops/welcome" / script),
        "--image", "pipka2219/gramly-welcome@sha256:" + "a" * 64, *arguments, "--apply"],
        env={**os.environ, "KUBECTL_COMMAND": str(wrapper), "TEST_CALLS": str(journal), "TEST_PEER": str(peer)},
        capture_output=True, text=True, check=False)
    assert result.returncode != 0
    calls = journal.read_text().splitlines()
    staging = "--environment" in arguments and arguments[arguments.index("--environment") + 1] == "staging"
    contours = ["gramly-staging", "gramly-welcome"] if staging else ["gramly-welcome", "gramly-staging"]
    expected = [f"-n {contour} get secret gramly-welcome-runtime -o json" for contour in contours]
    if not staging:
        expected.append("get namespace gramly-staging -o json")
    assert calls == expected
    assert "same-secret" not in result.stdout + result.stderr


@pytest.mark.parametrize("endpoint", ["https:///", "ftp://s3.example", "https://u:p@s3.example",
                                      "https://s3.example/path", "https://s3.example/?query=1",
                                      "https://s3.example/#fragment", "https://s3.example:bad",
                                      "https://s3.example:65536"])
def test_invalid_endpoint_rejected_even_without_peer(endpoint: str) -> None:
    candidate = config("stage")
    candidate["WELCOME_S3_ENDPOINT_URL"] = endpoint
    with pytest.raises(ValueError):
        isolation.validate(candidate, "")


@pytest.mark.parametrize("raw", ["null", "[]", "{}", '{"data":[]}', '{"data":{}}',
                                 '{"data":{"WELCOME_S3_ENDPOINT_URL":"@@@@"}}'])
def test_malformed_existing_peer_fails_closed(raw: str) -> None:
    with pytest.raises((KeyError, ValueError, TypeError)):
        isolation.validate(config("stage"), raw)


@pytest.mark.parametrize("environment", ["staging", "production"])
@pytest.mark.parametrize("read_error", [False, True])
def test_prepare_storage_failure_precedes_all_mutations_and_keeps_secrets_private(
    tmp_path: Path, environment: str, read_error: bool,
) -> None:
    journal = tmp_path / "calls"
    kubectl = tmp_path / "kubectl"
    kubectl.write_text('#!/bin/sh\necho "$*" >> "$TEST_CALLS"\n'
                       'if [ "$TEST_READ_ERROR" = 1 ]; then exit 1; fi\ncat "$TEST_PEER"\n')
    kubectl.chmod(0o700)
    candidate, peer_values = config("candidate"), config("peer")
    peer_values["WELCOME_S3_SECRET_ACCESS_KEY"] = candidate["WELCOME_S3_SECRET_ACCESS_KEY"]
    peer = json.loads(secret(peer_values))
    peer["data"]["WELCOME_VALKEY_URL"] = base64.b64encode(
        f'rediss://cache.example/{1 if environment == "staging" else 2}'.encode()).decode()
    peer_path = tmp_path / "peer.json"
    peer_path.write_text(json.dumps(peer))
    env_path = tmp_path / "candidate.env"
    env_path.write_text("\n".join(f"{key}='{value}'" for key, value in {
        **candidate, "WELCOME_S3_REGION_NAME": "us",
        "WELCOME_VALKEY_URL": f'rediss://cache.example/{2 if environment == "staging" else 1}',
    }.items()))
    result = subprocess.run(["bash", str(SCRIPT.parent / "prepare-welcome-secrets.sh"), str(env_path), environment],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "KUBECONFIG": "isolated",
             "TEST_CALLS": str(journal), "TEST_PEER": str(peer_path), "TEST_READ_ERROR": str(int(read_error))},
        capture_output=True, text=True, check=False)
    assert result.returncode != 0
    calls = journal.read_text().splitlines()
    assert len(calls) == (1 if read_error else 2)
    assert all("get secret gramly-welcome-runtime --ignore-not-found -o json" in call for call in calls)
    assert "candidate-secret" not in result.stdout + result.stderr
    assert "peer-access" not in result.stdout + result.stderr


@pytest.mark.parametrize("read_error", [False, True])
def test_backup_default_retains_existing_identity_or_fails_closed(tmp_path: Path, read_error: bool) -> None:
    journal = tmp_path / "calls"
    kubectl = tmp_path / "kubectl"
    kubectl.write_text('#!/bin/sh\necho "$*" >> "$TEST_CALLS"\n'
                       'if [ "$TEST_READ_ERROR" = 1 ]; then exit 1; fi\necho secret/gramly-cnpg-backup-s3\n')
    kubectl.chmod(0o700)
    result = subprocess.run(["bash", str(SCRIPT.parent / "prepare-cnpg-backup-secret.sh")],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "KUBECONFIG": "isolated",
             "TEST_CALLS": str(journal), "TEST_READ_ERROR": str(int(read_error))},
        capture_output=True, text=True, check=False)
    assert (result.returncode != 0) == read_error
    assert journal.read_text().splitlines() == ["-n gramly-crm get secret gramly-cnpg-backup-s3 --ignore-not-found -o name"]


def test_backup_rejects_staging_source_before_any_access(tmp_path: Path) -> None:
    kubectl = tmp_path / "kubectl"
    journal = tmp_path / "calls"
    kubectl.write_text('#!/bin/sh\necho "$*" >> "$TEST_CALLS"\nexit 1\n')
    kubectl.chmod(0o700)
    result = subprocess.run(["bash", str(SCRIPT.parent / "prepare-cnpg-backup-secret.sh"), "gramly-staging"],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "KUBECONFIG": "isolated",
             "TEST_CALLS": str(journal)}, capture_output=True, text=True, check=False)
    assert result.returncode != 0 and not journal.exists()
