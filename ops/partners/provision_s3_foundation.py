"""Provision only the approved isolated Partners namespace/S3 foundation and finite probe."""
import argparse
import base64
import json
import secrets
import subprocess
import time
from pathlib import Path

import boto3
import yaml
from botocore.config import Config
from botocore.exceptions import ClientError
from s3_credentials import ROLES, properties

ROOT = Path(__file__).resolve().parents[2]
NAMESPACE = "gramly-partners"
KUBECONFIG = "/Users/zhopniy_vlom/Desktop/vke-79dd127e-498c-4250-a75a-eb8f85778d0b.yaml"
CONTEXT = "admin@vke-79dd127e-498c-4250-a75a-eb8f85778d0b"
SECRETS = {
    "media": ("gramly-partners-media-s3", "PARTNERS_S3_ACCESS_KEY_ID", "PARTNERS_S3_SECRET_ACCESS_KEY"),
    "staging": ("gramly-partners-staging-media-s3", "PARTNERS_S3_ACCESS_KEY_ID", "PARTNERS_S3_SECRET_ACCESS_KEY"),
    "backup": ("gramly-partners-backup-s3", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
    "restore": ("gramly-partners-restore-s3", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
}


def kube(*args, payload=None):
    result = subprocess.run(["kubectl", "--kubeconfig", KUBECONFIG, "--context", CONTEXT, *args],
                            input=json.dumps(payload) if payload is not None else None,
                            capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(f"Approved kubectl operation failed: {args[0]} ({result.returncode})")
    return result.stdout


def get(kind, name, namespace=NAMESPACE):
    output = kube("get", kind, name, "-n", namespace, "--ignore-not-found", "-o", "json")
    return json.loads(output) if output.strip() else None


def apply(documents):
    kube("apply", "-f", "-", payload={"apiVersion": "v1", "kind": "List", "items": documents})


def secret(name, data):
    encoded = {key: base64.b64encode(value.encode()).decode() for key, value in data.items()}
    existing = get("secret", name)
    if existing:
        if existing["data"] != encoded:
            raise RuntimeError(f"Preserved Secret {name} does not match broker; refusing credential rotation")
        return "preserved"
    kube("create", "-f", "-", payload={"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
        "metadata": {"name": name, "namespace": NAMESPACE, "labels": {"app.kubernetes.io/component": "s3-broker"}},
        "data": encoded})
    return "created"


def read_properties(value):
    return dict(line.split("=", 1) for line in value.splitlines() if line and not line.startswith("#"))


def wait_ready(kind, name, timeout=240):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        document = get(kind, name)
        if any(condition.get("type") == "Ready" and condition.get("status") == "True"
               for condition in document.get("status", {}).get("conditions", [])):
            return
        time.sleep(3)
    raise RuntimeError(f"{kind}/{name} did not become Ready")


def provision():
    assert kube("config", "current-context").strip() == CONTEXT
    documents = list(yaml.safe_load_all(subprocess.check_output(
        ["kubectl", "kustomize", str(ROOT / "infra/kubernetes/apps/partners")], text=True)))
    namespace = list(yaml.safe_load_all((ROOT / "infra/kubernetes/apps/partners/namespace.yaml").read_text()))
    assert {item["kind"] for item in namespace} == {"Namespace", "PriorityClass", "ResourceQuota", "LimitRange"}
    network = [item for item in documents if item["kind"] == "NetworkPolicy"
               and item["metadata"]["name"] in {"default-deny", "partners-dns"}]
    broker = [item for item in documents if item["metadata"].get("labels", {}).get("app.kubernetes.io/component") == "s3-broker"]
    assert len(network) == 2 and len(broker) == 9
    assert {item["kind"] for item in broker} == {"Deployment", "Service", "ConfigMap", "PodDisruptionBudget", "Issuer", "Certificate", "NetworkPolicy"}
    assert [item["metadata"]["name"] for item in broker if item["kind"] == "Deployment"] == ["gramly-partners-s3"]
    apply(namespace)
    apply(network)
    print("Approved namespace/quota/priority/default-deny/DNS foundation applied", flush=True)
    existing = get("secret", "gramly-partners-s3-broker")
    if existing:
        contents = {key: base64.b64decode(value).decode() for key, value in existing["data"].items()}
        parsed = {role: read_properties(contents[f"{role}.properties"]) for role in ROLES}
        frontends = {role: (value["s3proxy.identity"], value["s3proxy.credential"]) for role, value in parsed.items()}
        upstream = parsed["media"]
        identity, credential = upstream["jclouds.identity"], upstream["jclouds.credential"]
        endpoint, region = upstream["jclouds.endpoint"], upstream["jclouds.region"]
        assert contents == properties(identity, credential, frontends, endpoint=endpoint, region=region)
    else:
        upstream = get("secret", "gramly-cnpg-backup-s3", "gramly-crm")
        values = {key: base64.b64decode(value).decode() for key, value in upstream["data"].items()}
        identity, credential, region = (values[key].strip() for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_REGION"))
        objectstore = get("objectstore", "gramly-crm-backups", "gramly-crm")
        endpoint = objectstore["spec"]["configuration"]["endpointURL"]
        assert endpoint == "https://ewr1.vultrobjects.com"
        frontends = {role: (secrets.token_hex(12), secrets.token_urlsafe(32)) for role in ROLES}
        contents = properties(identity, credential, frontends, endpoint=endpoint, region=region)
    assert endpoint == "https://ewr1.vultrobjects.com"
    provider = boto3.client("s3", endpoint_url=endpoint, region_name=region,
        aws_access_key_id=identity, aws_secret_access_key=credential,
        config=Config(connect_timeout=5, read_timeout=20, retries={"max_attempts": 1},
                      request_checksum_calculation="when_required", s3={"addressing_style": "path"}))
    bucket_proof = {}
    for bucket in ("gramly-partners", "gramly-partners-backups", "gramly-partners-staging"):
        try:
            provider.head_bucket(Bucket=bucket)
        except ClientError as error:
            if bucket != "gramly-partners-staging" or error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise RuntimeError(f"Dedicated bucket not ready: {bucket}") from None
            provider.create_bucket(Bucket=bucket, ACL="private")
        acl = provider.get_bucket_acl(Bucket=bucket)
        grants = acl["Grants"]
        assert grants and all(grant["Grantee"]["Type"] == "CanonicalUser"
            and grant["Grantee"]["ID"] == acl["Owner"]["ID"]
            and grant["Permission"] == "FULL_CONTROL" for grant in grants)
        bucket_proof[bucket] = "private owner-only ACL"
    provider.close()
    actions = {"gramly-partners-s3-broker": secret("gramly-partners-s3-broker", contents)}
    for role, (name, id_key, secret_key) in SECRETS.items():
        data = {id_key: frontends[role][0], secret_key: frontends[role][1]}
        if role == "backup":
            data["AWS_REGION"] = "us-east-1"
        if role == "restore":
            data["AWS_DEFAULT_REGION"] = "us-east-1"
        actions[name] = secret(name, data)
    apply([item for item in broker if item["kind"] in {"Issuer", "Certificate"}])
    wait_ready("certificate", "gramly-partners-s3-ca")
    wait_ready("certificate", "gramly-partners-s3-tls")
    print("Internal CA and gateway server certificates Ready; credential pairs frozen", flush=True)
    apply([item for item in broker if item["kind"] not in {"Issuer", "Certificate"}])
    deadline = time.monotonic() + 360
    while time.monotonic() < deadline:
        status = get("deployment", "gramly-partners-s3").get("status", {})
        if status.get("readyReplicas", 0) == 2 and status.get("updatedReplicas", 0) == 2:
            break
        time.sleep(3)
    else:
        raise RuntimeError("Two S3 broker replicas did not become Ready")
    print("Two isolated gateway replicas Ready", flush=True)
    return {"buckets": bucket_proof, "credential_actions": actions,
            "foundation": [f'{item["kind"]}/{item["metadata"]["name"]}' for item in namespace + network + broker]}


def probe():
    # Official v0.14.0 release, resolved linux/amd64 digest; Python only, never /manager.
    image = "ghcr.io/cloudnative-pg/plugin-barman-cloud-sidecar@sha256:b1f980db3e97942eafd7a063fb99cda03300e651f9fe9561ff1bcbe481c157c8"
    token = secrets.token_hex(5)
    name = "partners-s3-verification-" + token
    labels = {"app.kubernetes.io/name": "partners-s3-verification", "gramly.tech/s3-verification": token}
    meta = lambda suffix="": {"name": name + suffix, "namespace": NAMESPACE}
    env = [{"name": "VERIFICATION_PREFIX", "value": "partners-verification/" + token + "/"},
           {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"}]
    for role, (secret_name, id_key, secret_key) in SECRETS.items():
        for suffix, key in (("ID", id_key), ("SECRET", secret_key)):
            env.append({"name": role.upper() + "_" + suffix, "valueFrom": {"secretKeyRef": {"name": secret_name, "key": key}}})
    objects = [
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta(), "data": {"check.py": Path(__file__).with_name("check_s3_live.py").read_text()}},
        {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": meta("-ingress"), "spec": {
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "gramly-partners-s3"}}, "policyTypes": ["Ingress"],
            "ingress": [{"from": [{"podSelector": {"matchLabels": labels}}], "ports": [{"protocol": "TCP", "port": 8443}]}]}},
        {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": meta("-egress"), "spec": {
            "podSelector": {"matchLabels": labels}, "policyTypes": ["Ingress", "Egress"], "egress": [
                {"to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "gramly-partners-s3"}}}], "ports": [{"protocol": "TCP", "port": 8443}]}]}},
        {"apiVersion": "v1", "kind": "Pod", "metadata": {**meta(), "labels": labels}, "spec": {
            "restartPolicy": "Never", "activeDeadlineSeconds": 240, "automountServiceAccountToken": False,
            "priorityClassName": "gramly-partners-background", "nodeSelector": {"gramly.tech/partners-capacity": "approved"},
            "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "fsGroup": 10001, "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{"name": "verification", "image": image, "command": ["/venv/bin/python3", "/run/probe/check.py"], "env": env,
                "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}},
                "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "256Mi"}},
                "volumeMounts": [{"name": "script", "mountPath": "/run/probe", "readOnly": True}, {"name": "ca", "mountPath": "/run/ca", "readOnly": True}, {"name": "tmp", "mountPath": "/tmp"}]}],
            "volumes": [{"name": "script", "configMap": {"name": name}}, {"name": "ca", "secret": {"secretName": "gramly-partners-s3-ca", "items": [{"key": "ca.crt", "path": "ca.crt"}]}}, {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}}]}}
    ]
    try:
        apply(objects)
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            pod = get("pod", name)
            if pod.get("status", {}).get("phase") in {"Succeeded", "Failed"}:
                result = json.loads(kube("logs", name, "-n", NAMESPACE).strip().splitlines()[-1])
                result["probe_image"] = image
                return result
            time.sleep(3)
        raise RuntimeError("Finite S3 verification pod did not finish")
    finally:
        kube("delete", "-f", "-", "--ignore-not-found", "--wait=false", payload={"apiVersion": "v1", "kind": "List", "items": objects})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", required=True)
    parser.add_argument("--proof", type=Path, required=True)
    args = parser.parse_args()
    proof = provision()
    args.proof.write_text(json.dumps(proof, indent=2) + "\n")
    proof["verification"] = probe()
    listed = json.loads(kube("get", "secrets", "-n", NAMESPACE, "-o", "json"))
    proof["secret_metadata"] = [{"name": item["metadata"]["name"], "uid": item["metadata"]["uid"],
        "resourceVersion": item["metadata"]["resourceVersion"], "created": item["metadata"]["creationTimestamp"],
        "keys": sorted(item.get("data", {}))} for item in listed["items"]]
    args.proof.write_text(json.dumps(proof, indent=2) + "\n")
    print(json.dumps(proof), flush=True)
    if proof["verification"]["status"] != "passed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
