"""Apply only the approved 2x20Gi Partners CNPG pair, isolated logical staging and backup."""
import argparse
import base64
import json
import secrets
import time
from pathlib import Path

import yaml
from provision_s3_foundation import NAMESPACE, ROOT, apply, get, kube

CLUSTER = "gramly-partners-postgres"
PROOF = Path("/private/tmp/partners-database-proof-20261104.json")


def basic_auth(name, username):
    existing = get("secret", name)
    if existing:
        assert existing["type"] == "kubernetes.io/basic-auth"
        assert base64.b64decode(existing["data"]["username"]).decode() == username
        assert len(base64.b64decode(existing["data"]["password"])) >= 32
        action = "preserved"
    else:
        data = {"username": username, "password": secrets.token_urlsafe(48)}
        kube("create", "-f", "-", payload={"apiVersion": "v1", "kind": "Secret",
            "metadata": {"name": name, "namespace": NAMESPACE, "labels": {"cnpg.io/reload": "true"}},
            "type": "kubernetes.io/basic-auth", "data": {
                key: base64.b64encode(value.encode()).decode() for key, value in data.items()}})
        existing = get("secret", name)
        action = "created"
    return {"name": name, "uid": existing["metadata"]["uid"], "resourceVersion": existing["metadata"]["resourceVersion"],
            "keys": sorted(existing["data"]), "action": action}


def primary():
    name = get("cluster", CLUSTER)["status"]["currentPrimary"]
    assert name.startswith(CLUSTER + "-")
    return name


def sql(database, query):
    # Queries contain no credentials; local peer authentication only in the new Partners primary.
    return kube("exec", primary(), "-n", NAMESPACE, "-c", "postgres", "--", "psql", "-XAt",
                "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", database, "-c", query).strip()


def wait_cluster(timeout=600):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        cluster = get("cluster", CLUSTER)
        if cluster.get("status", {}).get("readyInstances") == 2 and any(
            item.get("type") == "Ready" and item.get("status") == "True"
            for item in cluster.get("status", {}).get("conditions", [])):
            return cluster
        time.sleep(5)
    raise RuntimeError("Approved database pair did not become2/2 Ready")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", required=True)
    parser.parse_args()
    assert get("namespace", NAMESPACE) is not None
    existing_pvcs = json.loads(kube("get", "pvc", "-n", NAMESPACE, "-o", "json"))["items"]
    assert len(existing_pvcs) <= 2 and all(item["metadata"].get("labels", {}).get("cnpg.io/cluster") == CLUSTER
        and item["spec"]["resources"]["requests"]["storage"] == "20Gi" for item in existing_pvcs)
    documents = list(yaml.safe_load_all((ROOT / "infra/kubernetes/apps/partners/postgres.yaml").read_text()))
    assert [(item["kind"], item["metadata"]["name"]) for item in documents] == [
        ("ObjectStore", "gramly-partners-backups"), ("Cluster", CLUSTER), ("ScheduledBackup", "gramly-partners-daily")]
    cluster = documents[1]
    assert cluster["spec"]["instances"] == 2
    assert cluster["spec"]["storage"] == {"storageClass": "vultr-block-storage-retain", "size": "20Gi"}
    assert not any(key in cluster["spec"] for key in ("walStorage", "tablespaces"))
    roles = yaml.safe_load((ROOT / "infra/kubernetes/apps/partners/staging-role.patch.yaml").read_text())["spec"]["managed"]["roles"]
    existing = get("cluster", CLUSTER)
    merged_roles = {role["name"]: role for role in (existing or {}).get("spec", {}).get("managed", {}).get("roles", [])}
    merged_roles.update({role["name"]: role for role in roles})
    cluster["spec"]["managed"] = {"roles": list(merged_roles.values())}
    proof = {"secrets": [basic_auth("gramly-partners-postgres-app", "gramly_partners"),
                         basic_auth("gramly-partners-staging-postgres-app", "gramly_partners_staging")]}
    policy = [item for item in yaml.safe_load_all((ROOT / "infra/kubernetes/apps/partners/network-policy.yaml").read_text())
              if item["metadata"]["name"] == "partners-db-ingress"]
    assert len(policy) == 1 and policy[0]["metadata"]["namespace"] == NAMESPACE
    kube("apply", "--dry-run=server", "-f", "-", payload={"apiVersion": "v1", "kind": "List", "items": policy + documents})
    proof["server_dry_run"] = "accepted including required synchronous any1"
    apply(policy + documents)
    proof["phase"] = "approved pair requested; exactly2x20Gi"
    PROOF.write_text(json.dumps(proof, indent=2) + "\n")
    print(json.dumps(proof), flush=True)
    ready = wait_cluster()
    proof["cluster_ready"] = {"readyInstances": ready["status"]["readyInstances"], "primary": ready["status"]["currentPrimary"]}
    PROOF.write_text(json.dumps(proof, indent=2) + "\n")
    print("Partners database pair2/2 Ready", flush=True)
    database = yaml.safe_load((ROOT / "infra/kubernetes/apps/partners/staging-database.yaml").read_text())
    apply([database])
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        state = get("database", database["metadata"]["name"])
        if (state.get("status", {}).get("applied") is True
                and state["status"].get("observedGeneration") == state["metadata"]["generation"]):
            break
        time.sleep(3)
    else:
        raise RuntimeError("Logical staging database did not become Ready")
    bootstrap = (ROOT / "ops/partners/bootstrap_staging.sql").read_text()
    # psql -c accepts SQL, while the source also contains the psql ON_ERROR_STOP directive.
    sql("gramly_partners_staging", "\n".join(line for line in bootstrap.splitlines() if not line.startswith("\\")))
    proof["sql_state"] = json.loads(sql("gramly_partners", "SELECT json_build_object('sync_commit',current_setting('synchronous_commit'),'sync_standbys',current_setting('synchronous_standby_names'),'sync_ready',public.partners_sync_ready(),'streaming_sync', (SELECT count(*) FROM pg_stat_replication WHERE state='streaming' AND sync_state IN ('sync','quorum')),'wal_segment_size',current_setting('wal_segment_size'))"))
    assert proof["sql_state"]["sync_commit"] == "on" and proof["sql_state"]["sync_ready"] and proof["sql_state"]["streaming_sync"] == 1
    proof["logical_isolation"] = json.loads(sql("postgres", "SELECT json_agg(json_build_object('role',r.rolname,'superuser',r.rolsuper,'createdb',r.rolcreatedb,'createrole',r.rolcreaterole,'prod_connect',has_database_privilege(r.oid,'gramly_partners','CONNECT'),'stage_connect',has_database_privilege(r.oid,'gramly_partners_staging','CONNECT'))) FROM pg_roles r WHERE r.rolname IN ('gramly_partners','gramly_partners_staging')"))
    assert all(not row["superuser"] and not row["createdb"] and not row["createrole"] for row in proof["logical_isolation"])
    assert all(row["prod_connect"] == (row["role"] == "gramly_partners") and row["stage_connect"] == (row["role"] == "gramly_partners_staging") for row in proof["logical_isolation"])
    sql("postgres", "SELECT pg_switch_wal()")
    backup_name = "gramly-partners-initial-20261104"
    if get("backup", backup_name) is None:
        apply([{"apiVersion": "postgresql.cnpg.io/v1", "kind": "Backup", "metadata": {"name": backup_name, "namespace": NAMESPACE},
            "spec": {"cluster": {"name": CLUSTER}, "method": "plugin", "pluginConfiguration": {"name": "barman-cloud.cloudnative-pg.io"}, "target": "prefer-standby"}}])
    print("Logical isolation and required sync verified; initial physical backup requested", flush=True)
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        backup = get("backup", backup_name)
        if backup.get("status", {}).get("phase") == "completed":
            break
        if backup.get("status", {}).get("phase") == "failed":
            raise RuntimeError("Initial physical backup failed; inspect new Partners backup status")
        time.sleep(5)
    else:
        raise RuntimeError("Initial physical backup did not complete within bounded wait")
    proof["backup"] = {key: value for key, value in backup["status"].items() if key in {
        "phase", "backupId", "beginLSN", "endLSN", "beginWal", "endWal", "startedAt", "stoppedAt", "serverName", "instanceID"}}
    proof["post_backup_wal_switch"] = sql("postgres", "SELECT pg_switch_wal()")
    expected = proof["backup"]["endWal"]
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        proof["archiver"] = json.loads(sql("postgres", "SELECT json_build_object('archived_count',archived_count,'last_archived_wal',last_archived_wal,'last_archived_time',last_archived_time,'failed_count',failed_count,'last_failed_time',last_failed_time) FROM pg_stat_archiver"))
        archived = proof["archiver"]["last_archived_wal"]
        if archived and archived[:8] == expected[:8] and archived >= expected:
            break
        time.sleep(3)
    else:
        raise RuntimeError("Ending base-backup WAL was not archived within bounded wait")
    proof["wal_end_covered"] = True
    proof["timeline"] = int(sql("postgres", "SELECT timeline_id FROM pg_control_checkpoint()"))
    pvcs = json.loads(kube("get", "pvc", "-n", NAMESPACE, "-o", "json"))["items"]
    assert len(pvcs) == 2 and all(item["status"]["phase"] == "Bound" and item["spec"]["resources"]["requests"]["storage"] == "20Gi" for item in pvcs)
    proof["volumes"] = [{"name": item["metadata"]["name"], "volume": item["spec"]["volumeName"], "size": "20Gi", "phase": "Bound"} for item in pvcs]
    proof["phase"] = "pair2/2 ready; required sync/logical isolation/basebackup/WAL verified"
    PROOF.write_text(json.dumps(proof, indent=2) + "\n")
    print(json.dumps(proof), flush=True)


if __name__ == "__main__":
    main()
