"""Finite synthetic protocol check using only task-owned Docker Desktop containers."""
import argparse
import base64
import hashlib
import io
import json
import os
import secrets
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import urlopen

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from s3_credentials import NGINX_IMAGE, ROLES, S3PROXY_IMAGE, properties

ROOT = Path(__file__).resolve().parents[2]
MINIO_IMAGE = "docker.io/minio/minio@sha256:14cea493d9a34af32f524e538b8346cf79f3321eff8e708c1e2960462bd8936e"
DOCKER = ["docker", "--context", "desktop-linux"]


def docker(*args, env=None, check=True):
    return subprocess.run([*DOCKER, *args], env=env, check=check, capture_output=True, text=True)


def endpoint(name, port, secure=False):
    for _ in range(100):
        address = docker("port", name, str(port), check=False).stdout.strip()
        if address.startswith("127.0.0.1:"):
            return ("https://" if secure else "http://") + address
        time.sleep(0.1)
    raise RuntimeError("Task-owned container did not publish its localhost port")


def client(url, identity, credential, ca=None):
    return boto3.client("s3", endpoint_url=url, aws_access_key_id=identity, aws_secret_access_key=credential,
                        region_name="us-east-1", verify=ca, config=Config(signature_version="s3v4", connect_timeout=2,
                        read_timeout=10, retries={"max_attempts": 0}, s3={"addressing_style": "path"}))


def denied(operation, **kwargs):
    try:
        operation(**kwargs)
    except ClientError as error:
        assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 403
    else:
        raise AssertionError("A forbidden synthetic S3 operation succeeded")


def check_protocol(clients, upstream):
    media, backup, restore = (clients[role] for role in ("media", "backup", "restore"))
    media.put_object(Bucket=ROLES["media"], Key="partners/catalog/synthetic.mp4", Body=b"synthetic")
    assert media.get_object(Bucket=ROLES["media"], Key="partners/catalog/synthetic.mp4")["Body"].read() == b"synthetic"
    clients["staging"].put_object(Bucket=ROLES["staging"], Key="stage-marker", Body=b"stage-only")
    key = "cnpg/gramly-partners/gramly-partners-postgres/base/synthetic"
    backup.put_object(Bucket=ROLES["backup"], Key=key, Body=b"backup-marker")
    assert restore.get_object(Bucket=ROLES["restore"], Key=key)["Body"].read() == b"backup-marker"
    assert restore.head_object(Bucket=ROLES["restore"], Key=key)["ContentLength"] == 13
    for role, current in clients.items():
        assert current.list_objects_v2(Bucket=ROLES[role])["KeyCount"] == 1
        for other, bucket in ROLES.items():
            if other != role:
                denied(current.list_objects_v2, Bucket=bucket)
                denied(current.put_object, Bucket=bucket, Key="forbidden-cross-identity", Body=b"forbidden")
        denied(current.list_buckets)
        denied(current.list_objects_v2, Bucket="unrelated-synthetic")
        denied(current.get_object, Bucket="gramly-partners-backups", Key=key)
        denied(current.create_bucket, Bucket=ROLES[role])
        denied(current.delete_bucket, Bucket=ROLES[role])
        denied(current.copy_object, Bucket=ROLES[role], Key="copy", CopySource="unrelated-synthetic/marker")
    denied(restore.put_object, Bucket=ROLES["restore"], Key=key, Body=b"forbidden")
    denied(restore.delete_object, Bucket=ROLES["restore"], Key=key)
    denied(restore.delete_objects, Bucket=ROLES["restore"], Delete={"Objects": [{"Key": key}]})
    denied(restore.create_multipart_upload, Bucket=ROLES["restore"], Key="forbidden")
    denied(media.put_object, Bucket=ROLES["media"], Key="public", Body=b"x", ACL="public-read")
    denied(media.put_object_acl, Bucket=ROLES["media"], Key="partners/catalog/synthetic.mp4", ACL="public-read")
    # Exercise the application's managed multipart path, then explicit Barman-style parts and deletion.
    payload = b"m" * (20 * 1024 * 1024)
    media.upload_fileobj(io.BytesIO(payload), ROLES["media"], "partners/catalog/multipart.mp4",
                         ExtraArgs={"ContentType": "video/mp4"})
    restored = media.get_object(Bucket=ROLES["media"], Key="partners/catalog/multipart.mp4")["Body"].read()
    assert hashlib.sha256(restored).digest() == hashlib.sha256(payload).digest()
    try:
        media.put_object(Bucket=ROLES["media"], Key="wrong-required-md5", Body=b"required-checksum",
                         ContentMD5=base64.b64encode(bytes(16)).decode())
    except ClientError as error:
        assert error.response["Error"]["Code"] == "BadDigest"
    else:
        raise AssertionError("A required explicit checksum was not validated")
    checksums = []
    backup.meta.events.register("before-send.s3.DeleteObjects", lambda request, **kwargs: checksums.append(
        any(name.lower() in {"content-md5", "x-amz-checksum-crc32", "x-amz-checksum-sha256"}
            for name in request.headers)))
    upload = backup.create_multipart_upload(Bucket=ROLES["backup"], Key="multipart")
    upload_id = upload["UploadId"]
    parts = []
    for number in (1, 2):
        part = backup.upload_part(Bucket=ROLES["backup"], Key="multipart", UploadId=upload_id,
                                  PartNumber=number, Body=b"b" * (5 * 1024 * 1024))
        parts.append({"ETag": part["ETag"], "PartNumber": number})
    assert len(backup.list_parts(Bucket=ROLES["backup"], Key="multipart", UploadId=upload_id)["Parts"]) == 2
    assert backup.list_multipart_uploads(Bucket=ROLES["backup"])["Uploads"]
    denied(backup.upload_part_copy, Bucket=ROLES["backup"], Key="multipart", UploadId=upload_id,
           PartNumber=1, CopySource="unrelated-synthetic/marker")
    denied(restore.upload_part, Bucket=ROLES["restore"], Key="multipart", UploadId=upload_id,
           PartNumber=1, Body=b"forbidden")
    backup.complete_multipart_upload(Bucket=ROLES["backup"], Key="multipart", UploadId=upload_id,
                                     MultipartUpload={"Parts": parts})
    assert restore.head_object(Bucket=ROLES["restore"], Key="multipart")["ContentLength"] == 10 * 1024 * 1024
    upload = backup.create_multipart_upload(Bucket=ROLES["backup"], Key="aborted")
    backup.abort_multipart_upload(Bucket=ROLES["backup"], Key="aborted", UploadId=upload["UploadId"])
    backup.delete_objects(Bucket=ROLES["backup"], Delete={"Objects": [{"Key": "multipart"}]})
    assert checksums and all(checksums), "DeleteObjects must retain its required request checksum"
    assert upstream.get_object(Bucket="unrelated-synthetic", Key="marker")["Body"].read() == b"untouched"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--barman-python", required=True, help="Isolated Python with Barman3.19.1 and boto3")
    args = parser.parse_args()
    suffix = secrets.token_hex(5)
    network, backend, proxy, gate = (f"partners-s3-check-{suffix}-{name}" for name in ("net", "backend", "proxy", "gate"))
    identities = {role: (secrets.token_hex(12), secrets.token_urlsafe(32)) for role in ROLES}
    upstream_identity, upstream_credential = secrets.token_hex(12), secrets.token_urlsafe(32)
    containers = []
    with tempfile.TemporaryDirectory(prefix="partners-s3-check-") as directory:
        work = Path(directory)
        work.chmod(0o755)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-keyout", str(work / "tls.key"), "-out", str(work / "tls.crt"),
                        "-subj", "/CN=partners-local-check", "-addext", "subjectAltName=IP:127.0.0.1"],
                       check=True, capture_output=True)
        (work / "tls.key").chmod(0o444)
        for name, content in properties(upstream_identity, upstream_credential, identities,
                                        endpoint="http://backend:9000", region="us-east-1").items():
            (work / name).write_text(content)
            (work / name).chmod(0o444)
        for image in (MINIO_IMAGE, S3PROXY_IMAGE, NGINX_IMAGE):
            if docker("image", "inspect", image, check=False).returncode:
                docker("pull", "--platform", "linux/amd64", image)
        docker("network", "create", network)
        try:
            env = {**os.environ, "MINIO_ROOT_USER": upstream_identity, "MINIO_ROOT_PASSWORD": upstream_credential}
            docker("run", "-d", "--name", backend, "--network", network, "--network-alias", "backend",
                   "--memory", "512m", "--cpus", "1", "-p", "127.0.0.1::9000", "--tmpfs", "/data",
                   "--env", "MINIO_ROOT_USER", "--env", "MINIO_ROOT_PASSWORD", MINIO_IMAGE,
                   "server", "/data", env=env)
            containers.append(backend)
            upstream = client(endpoint(backend, 9000), upstream_identity, upstream_credential)
            for attempt in range(60):
                try:
                    upstream.list_buckets()
                    break
                except (BotoCoreError, ClientError):
                    time.sleep(0.5)
            else:
                raise RuntimeError("Synthetic S3 backend did not become ready")
            for bucket in ("gramly-partners", "gramly-partners-backups", "gramly-partners-staging", "unrelated-synthetic"):
                upstream.create_bucket(Bucket=bucket)
            upstream.put_object(Bucket="unrelated-synthetic", Key="marker", Body=b"untouched")
            docker("run", "-d", "--name", proxy, "--network", network, "--platform", "linux/amd64",
                   "--memory", "512m", "--cpus", "0.5", "--user", "10001:10001", "--read-only",
                   "--cap-drop", "ALL", "--tmpfs", "/tmp", "-p", "127.0.0.1::8443",
                   "--mount", f"type=bind,src={work},dst=/run/s3,readonly", "--entrypoint", "java",
                   S3PROXY_IMAGE, "-Xmx256m", "-XX:MaxDirectMemorySize=64m", "-XX:ActiveProcessorCount=2",
                   "-DLOG_LEVEL=warn", "-jar", "/opt/s3proxy/s3proxy", "--properties", "/run/s3/media.properties",
                   "--properties", "/run/s3/backup.properties", "--properties", "/run/s3/restore.properties",
                   "--properties", "/run/s3/staging.properties")
            containers.append(proxy)
            docker("run", "-d", "--name", gate, "--network", f"container:{proxy}", "--memory", "64m",
                   "--cpus", "0.1", "--user", "101:101", "--read-only", "--cap-drop", "ALL", "--tmpfs", "/tmp",
                   "--mount", f"type=bind,src={ROOT / 'infra/kubernetes/apps/partners/s3-gate.conf'},dst=/etc/nginx/nginx.conf,readonly",
                   "--mount", f"type=bind,src={work},dst=/run/tls,readonly",
                   "--entrypoint", "nginx", NGINX_IMAGE, "-g", "daemon off;")
            containers.append(gate)
            url = endpoint(proxy, 8443, secure=True)
            for attempt in range(60):
                try:
                    with urlopen(url + "/healthz", timeout=1,
                                 context=ssl.create_default_context(cafile=str(work / "tls.crt"))) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(0.5)
            else:
                raise RuntimeError("Synthetic broker did not become ready")
            # Document the pinned engine's unsupported optional streaming multipart CRC32.
            default_profile = boto3.client("s3", endpoint_url=url, region_name="us-east-1",
                aws_access_key_id=identities["media"][0], aws_secret_access_key=identities["media"][1],
                verify=str(work / "tls.crt"), config=Config(signature_version="s3v4",
                request_checksum_calculation="when_supported", retries={"max_attempts": 0},
                s3={"addressing_style": "path"}))
            try:
                default_profile.upload_fileobj(io.BytesIO(b"c" * (10 * 1024 * 1024)), ROLES["media"], "unsupported-default")
            except ClientError as error:
                assert error.response["Error"]["Code"] == "InvalidArgument"
            else:
                raise AssertionError("Expected pinned engine optional checksum limitation changed")
            finally:
                default_profile.close()
            os.environ.update(AWS_REQUEST_CHECKSUM_CALCULATION="when_required", AWS_CA_BUNDLE=str(work / "tls.crt"))
            clients = {role: client(url, *pair, ca=str(work / "tls.crt")) for role, pair in identities.items()}
            sys.path.insert(0, str(ROOT / "services/partners/src"))
            from gramly_partners.media import storage
            clients["media"].close()
            clients["media"] = storage(SimpleNamespace(s3_endpoint_url=url, s3_region_name="us-east-1",
                s3_access_key_id=identities["media"][0], s3_secret_access_key=identities["media"][1],
                s3_addressing_style="path"))
            assert clients["media"].meta.config.request_checksum_calculation == "when_required"
            assert clients["media"].meta.config.response_checksum_validation == "when_supported"
            denied(client(url, identities["media"][0], secrets.token_urlsafe(32), ca=str(work / "tls.crt")).list_objects_v2,
                   Bucket=ROLES["media"])
            try:
                urlopen(url + "/gramly-partners", context=ssl.create_default_context(cafile=str(work / "tls.crt")))
            except HTTPError as error:
                assert error.code == 403
            else:
                raise AssertionError("Anonymous bucket access was accepted")
            check_protocol(clients, upstream)
            result = subprocess.run([args.barman_python, str(Path(__file__).with_name("check_s3_barman.py"))],
                input=json.dumps({"endpoint": url, "ca": str(work / "tls.crt"), **identities}),
                text=True, capture_output=True, check=True)
            print(result.stdout.strip())
            assert not docker("port", proxy, "8080", check=False).stdout.strip()
            memory_peaks = {}
            for name, role in ((proxy, "s3proxy"), (gate, "nginx")):
                measurement = docker("exec", name, "cat", "/sys/fs/cgroup/memory.peak", check=False)
                if measurement.returncode == 0:
                    memory_peaks[role] = int(measurement.stdout.strip())
                assert docker("inspect", "--format", "{{.State.OOMKilled}}", name).stdout.strip() == "false"
            print(json.dumps({"status": "passed", "identities": len(ROLES), "backend": "isolated synthetic MinIO",
                              "checks": "own/cross bucket, root/unknown, copy/ACL, multipart, read-only, required MD5, private engine",
                              "default_optional_crc32": "unsupported; explicit request when_required profile tested",
                              "cgroup_memory_peak_bytes": memory_peaks}))
        except Exception:
            for name in containers:
                logs = docker("logs", "--tail", "30", name, check=False)
                diagnostic = logs.stdout + logs.stderr
                for secret in (upstream_identity, upstream_credential, *(item for pair in identities.values() for item in pair)):
                    diagnostic = diagnostic.replace(secret, "[synthetic credential redacted]")
                print(f"Synthetic container {name}: {diagnostic}")
            raise
        finally:
            for name in reversed(containers):
                docker("rm", "-f", name, check=False)
            docker("network", "rm", network, check=False)


if __name__ == "__main__":
    main()
