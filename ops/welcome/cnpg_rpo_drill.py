"""Restore-check-only primary failure and strict synchronous webhook acceptance drill.

Never accepts a production namespace. Credentials stay in memory. API requests
run locally against the actual route and repository, without Telegram calls.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
import re
import shlex
import subprocess
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

NS = "gramly-restore-check"
CLUSTER = "gramly-crm-restore-check"
K = shlex.split(os.environ.get("KUBECTL_COMMAND", "kubectl"))


def kube(*args: str) -> str:
    return subprocess.run([*K, "-n", NS, *args], check=True, text=True, capture_output=True,
                          timeout=40).stdout.strip()


def state() -> dict[str, Any]:
    return json.loads(kube("get", "cluster", CLUSTER, "-o", "json"))


def sql(pod: str, database: str, statement: str) -> str:
    return kube("exec", pod, "-c", "postgres", "--", "psql", "-X", "-d", database,
                "-v", "ON_ERROR_STOP=1", "-Atc", statement)


def wait_ready(*, different_from: str = "", timeout: int = 240) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = state().get("status", {})
        primary = status.get("currentPrimary", "")
        if primary and primary != different_from and status.get("readyInstances") == 2:
            return str(primary)
        time.sleep(3)
    raise RuntimeError("Isolated cluster did not reach two ready instances")


async def webhook_without_standby(primary: str, replica: str) -> dict[str, int]:
    # Port-forward is loopback-only and points to the isolated primary pod.
    secret = json.loads(kube("get", "secret", CLUSTER + "-superuser", "-o", "json"))
    password = base64.b64decode(secret["data"]["password"]).decode()
    identity_sql = ("SELECT system_identifier::text || ':' || "
        "EXTRACT(EPOCH FROM pg_postmaster_start_time())::text || ':' || "
        "current_database() || ':' || pg_is_in_recovery()::text FROM pg_control_system()")
    expected_identity = sql(primary, "gramly_welcome", identity_sql)
    assert expected_identity.endswith(":gramly_welcome:false")
    forward = await asyncio.create_subprocess_exec(*K, "-n", NS, "port-forward", "pod/" + primary,
        ":5432", "--address", "127.0.0.1", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        assert forward.stdout
        startup = await asyncio.wait_for(forward.stdout.readline(), 30)
        match = re.fullmatch(rb"Forwarding from 127\.0\.0\.1:(\d+) -> 5432\s*", startup)
        if not match or forward.returncode is not None:
            raise RuntimeError("Isolated port-forward did not acquire its own loopback port")
        port = int(match.group(1))
    except BaseException:
        if forward.returncode is None:
            forward.terminate()
        await forward.wait()
        raise
    url = URL.create("postgresql+asyncpg", username="postgres", password=password,
                     host="127.0.0.1", port=port, database="gramly_welcome")
    engine = create_async_engine(url, hide_parameters=True, pool_size=2, max_overflow=0,
                                 connect_args={"server_settings": {"statement_timeout": "2000",
                                                                   "synchronous_commit": "on"}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    from fastapi import FastAPI
    from gramly_welcome.api import router
    from gramly_welcome.config import Settings, get_settings
    from gramly_welcome.db import session_dependency
    app = FastAPI()
    app.include_router(router)

    async def session_override() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    app.dependency_overrides[session_dependency] = session_override
    app.dependency_overrides[get_settings] = lambda: Settings(interface_webhook_secret="isolated-rpo-drill")
    logging.getLogger("sqlalchemy.engine").setLevel(logging.ERROR)
    headers = {"X-Telegram-Bot-Api-Secret-Token": "isolated-rpo-drill"}
    update_id = 8_000_000_000_000_000 + int(time.time())
    try:
        for _ in range(40):
            try:
                async with engine.connect() as connection:
                    identity = await connection.scalar(text(identity_sql))
                    if forward.returncode is not None or identity != expected_identity:
                        raise RuntimeError("Port-forward does not point to the isolated primary")
                    break
            except (SQLAlchemyError, OSError, TimeoutError):
                if forward.returncode is not None:
                    raise RuntimeError("Isolated port-forward stopped") from None
                await asyncio.sleep(0.25)
        else:
            raise RuntimeError("Isolated port-forward was not ready")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://isolated") as client:
            normal = await client.post("/welcome/webhook/", headers=headers, json={"update_id": update_id})
            assert normal.status_code == 200 and normal.json()["duplicate"] is False
            kube("annotate", "cluster", CLUSTER, "cnpg.io/fencedInstances=" + json.dumps([replica]), "--overwrite")
            deadline = time.monotonic() + 60
            while sql(primary, "postgres", "SELECT count(*) FROM pg_stat_replication WHERE state='streaming'") != "0":
                if time.monotonic() > deadline:
                    raise RuntimeError("Isolated standby did not stop streaming")
                await asyncio.sleep(1)
            fresh = await asyncio.wait_for(client.post("/welcome/webhook/", headers=headers,
                json={"update_id": update_id + 1}), 10)
            # Retry both a confirmed event and the locally committed event whose
            # synchronous acknowledgement timed out. Every attempt must fail.
            replays = [await asyncio.wait_for(client.post("/welcome/webhook/", headers=headers,
                json={"update_id": replay_id}), 10) for replay_id in
                [update_id, update_id + 1, update_id, update_id + 1]]
            result = {"healthy_webhook": normal.status_code, "no_standby_new": fresh.status_code,
                      "no_standby_replay": max(replay.status_code for replay in replays),
                      "replays_tested": len(replays)}
            print(json.dumps(result), flush=True)
            assert fresh.status_code == 503 and all(replay.status_code == 503 for replay in replays), "An unconfirmed event was acknowledged"
            return result
    finally:
        kube("annotate", "cluster", CLUSTER, "cnpg.io/fencedInstances-", "--overwrite")
        await engine.dispose()
        forward.terminate()
        try:
            await asyncio.wait_for(forward.wait(), 10)
        except TimeoutError:
            forward.kill()
            await forward.wait()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--webhook-only", action="store_true", help="Repeat API acceptance checks without another failover")
    args = parser.parse_args()
    namespace = json.loads(kube("get", "namespace", NS, "-o", "json"))
    labels = namespace["metadata"].get("labels", {})
    assert labels.get("gramly.tech/environment") == "restore-check"
    assert labels.get("gramly.tech/contour") == "isolated"
    cluster = state()
    assert cluster["metadata"]["labels"].get("app.kubernetes.io/name") == "gramly-cnpg-restore-check"
    assert cluster["spec"]["postgresql"]["synchronous"] == {"method": "any", "number": 1, "dataDurability": "required"}
    primary = wait_ready()
    assert sql(primary, "postgres", "SHOW synchronous_commit") == "on"
    standby_names = sql(primary, "postgres", "SHOW synchronous_standby_names")
    assert "ANY 1" in standby_names.upper()
    next_primary = primary
    if not args.webhook_only:
        sql(primary, "postgres", "DROP DATABASE IF EXISTS gramly_rpo_drill")
        sql(primary, "postgres", "CREATE DATABASE gramly_rpo_drill")
        sql(primary, "gramly_rpo_drill", "CREATE TABLE committed_marker(id integer PRIMARY KEY); "
            "INSERT INTO committed_marker SELECT generate_series(1,100)")
        print(json.dumps({"confirmed_before_failure": 100, "primary": primary}), flush=True)
        # Deliberately lose only this isolated primary pod. No node mutation.
        kube("delete", "pod", primary, "--grace-period=0", "--force", "--wait=false")
        next_primary = wait_ready(different_from=primary)
        assert sql(next_primary, "gramly_rpo_drill", "SELECT count(*) || ':' || sum(id) FROM committed_marker") == "100:5050"
        print(json.dumps({"automatic_failover": True, "new_primary": next_primary, "lost_committed": 0}), flush=True)
    replica = next(p["metadata"]["name"] for p in json.loads(kube("get", "pods", "-l", "cnpg.io/cluster=" + CLUSTER,
                     "-o", "json"))["items"] if p["metadata"]["name"] != next_primary and p["metadata"].get("labels", {}).get("role") == "replica")
    asyncio.run(webhook_without_standby(next_primary, replica))
    wait_ready()
    print("Strict RPO drill passed; production unchanged.", flush=True)


if __name__ == "__main__":
    main()
