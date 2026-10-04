from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

_path = Path(__file__).resolve().parents[3] / "infra/kubernetes/scripts/validate-welcome-valkey-isolation.py"
_spec = importlib.util.spec_from_file_location("valkey_isolation", _path)
assert _spec is not None and _spec.loader is not None
isolation = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(isolation)


def secret(url: str) -> str:
    return json.dumps({"data": {"WELCOME_VALKEY_URL": base64.b64encode(url.encode()).decode()}})


@pytest.mark.parametrize("candidate", [
    "redis://staging:secret@CACHE.EXAMPLE.:6379/01",
    "rediss://other-password@cache.example/1",
    "rediss://cache.example/2?db=1",
    "redis://cache.%65xample/%31",
    "rediss://cache.example/1?port=6379",
])
def test_same_logical_db_rejected_despite_credentials_and_url_spelling(candidate: str) -> None:
    with pytest.raises(ValueError, match="separate"):
        isolation.validate(candidate, secret("rediss://production:secret@cache.example:6379/1"))


@pytest.mark.parametrize("candidate", [
    "rediss://cache.example:6379/2", "redis://isolated-cache.example:6379/1", "redis://cache.example:6380/1",
])
def test_separate_logical_db_allowed(candidate: str) -> None:
    isolation.validate(candidate, secret("rediss://cache.example:6379/1"))


def test_absent_contour_can_be_bootstrapped() -> None:
    isolation.validate("redis://cache.example/0", "")


@pytest.mark.parametrize("candidate", ["https://cache.example/1", "redis:///1", "redis://cache.example/-1"])
def test_invalid_runtime_url_rejected(candidate: str) -> None:
    with pytest.raises(ValueError):
        isolation.validate(candidate, "")


def test_incomplete_peer_secret_fails_closed() -> None:
    with pytest.raises(KeyError):
        isolation.validate("redis://cache.example/1", json.dumps({"data": {}}))


@pytest.mark.parametrize("environment,database", [("staging", 1), ("staging", 3), ("production", 2), ("production", 3)])
def test_contour_indexes_prevent_simultaneous_bootstrap_and_reconfiguration(environment: str, database: int) -> None:
    with pytest.raises(ValueError, match="reserves"):
        isolation.validate(f"redis://cache.example/{database}", "", environment)


@pytest.mark.parametrize("environment,database", [("staging", 2), ("production", 1)])
def test_assigned_contour_index_can_be_bootstrapped(environment: str, database: int) -> None:
    isolation.validate(f"redis://cache.example/{database}", "", environment)


def test_query_port_matches_runtime() -> None:
    from redis.asyncio.connection import ConnectionPool

    url = "rediss://cache.example/1?port=16752"
    actual = ConnectionPool.from_url(url).make_connection()
    assert isolation.redis_identity(url) == (actual.host, actual.port, actual.db)
    with pytest.raises(ValueError, match="separate"):
        isolation.validate(url, secret("rediss://cache.example:16752/1"))


@pytest.mark.parametrize("peer", ["rediss://[0:0:0:0:0:0:0:1]:16752/1", "rediss://other-dns-name/1"])
def test_legacy_peer_must_use_its_own_index_even_when_address_differs(peer: str) -> None:
    with pytest.raises(ValueError, match="Existing peer"):
        isolation.validate("rediss://[::1]:16752/1", secret(peer), "production")


@pytest.mark.parametrize("environment", ["staging", "production"])
@pytest.mark.parametrize("peer_read_error", [False, True])
def test_preflight_rejects_before_any_kubernetes_mutation(
    tmp_path: Path, environment: str, peer_read_error: bool,
) -> None:
    journal = tmp_path / "calls"
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "$TEST_CALLS"\n'
        'if [ "$TEST_PEER_READ_ERROR" = 1 ]; then exit 1; fi\n'
        'cat "$TEST_PEER_SECRET"\n',
    )
    kubectl.chmod(0o700)
    peer = tmp_path / "peer.json"
    peer.write_text(secret("rediss://peer:secret@cache.example:6379/1"))
    config = tmp_path / "welcome.env"
    config.write_text(
        "WELCOME_VALKEY_URL='rediss://candidate:secret@CACHE.EXAMPLE.:6379/2?db=1'\n"
        "WELCOME_S3_ENDPOINT_URL=https://s3.example\n"
        "WELCOME_S3_REGION_NAME=isolated\nWELCOME_S3_BUCKET_NAME=isolated\n"
        "WELCOME_S3_ACCESS_KEY_ID=isolated\nWELCOME_S3_SECRET_ACCESS_KEY=isolated\n",
    )
    result = subprocess.run(
        ["bash", str(_path.parent / "prepare-welcome-secrets.sh"), str(config), environment],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "KUBECONFIG": "isolated",
             "TEST_CALLS": str(journal), "TEST_PEER_SECRET": str(peer),
             "TEST_PEER_READ_ERROR": str(int(peer_read_error))},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0
    calls = journal.read_text().splitlines()
    assert len(calls) == 1
    assert "get secret gramly-welcome-runtime --ignore-not-found -o json" in calls[0]
    assert "candidate:secret" not in result.stdout + result.stderr
    assert "peer:secret" not in result.stdout + result.stderr
