"""Finite in-cluster S3 verification; credentials come only from limited Secret references."""
import hashlib
import io
import json
import os
import socket
import ssl
from urllib.parse import urlparse

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

BUCKETS = {"media": "gramly-partners", "backup": "partners-backup-write",
           "restore": "partners-backup-read", "staging": "gramly-partners-staging"}
ENDPOINT = "https://gramly-partners-s3.gramly-partners.svc.cluster.local:8443"
PREFIX = os.environ["VERIFICATION_PREFIX"]
CLIENTS = {role: boto3.client("s3", endpoint_url=ENDPOINT, region_name="us-east-1",
    aws_access_key_id=os.environ[f"{role.upper()}_ID"], aws_secret_access_key=os.environ[f"{role.upper()}_SECRET"],
    verify="/run/ca/ca.crt", config=Config(signature_version="s3v4", connect_timeout=5, read_timeout=30,
    retries={"max_attempts": 1}, request_checksum_calculation="when_required", s3={"addressing_style": "path"}))
    for role in BUCKETS}


def denied(client, operation, **kwargs):
    try:
        getattr(client, operation)(**kwargs)
    except ClientError as error:
        assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 403
    else:
        raise AssertionError("Forbidden S3 operation succeeded")


def main():
    proof = {"prefix": PREFIX, "status": "failed", "cleanup": {}, "denials": 0}
    try:
        target = urlparse(ENDPOINT)
        context = ssl.create_default_context(cafile="/run/ca/ca.crt")
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        with (socket.create_connection((target.hostname, target.port), timeout=5) as connection,
              context.wrap_socket(connection, server_hostname=target.hostname) as secure):
            proof["tls"] = {"hostname_verified": target.hostname, "protocol": secure.version()}
        for role in ("media", "backup", "staging"):
            CLIENTS[role].put_object(Bucket=BUCKETS[role], Key=PREFIX + "marker", Body=b"private-verification")
        for role, client in CLIENTS.items():
            assert client.get_object(Bucket=BUCKETS[role], Key=PREFIX + "marker")["Body"].read() == b"private-verification"
            assert client.list_objects_v2(Bucket=BUCKETS[role], Prefix=PREFIX)["KeyCount"] == 1
            for other, bucket in BUCKETS.items():
                if other != role:
                    denied(client, "list_objects_v2", Bucket=bucket, Prefix=PREFIX)
                    denied(client, "put_object", Bucket=bucket, Key=PREFIX + "forbidden", Body=b"denied")
                    proof["denials"] += 2
            for operation, kwargs in (
                ("list_buckets", {}),
                ("list_objects_v2", {"Bucket": "gramly-partners-no-route"}),
                ("get_object", {"Bucket": "gramly-partners-backups", "Key": PREFIX + "marker"}),
                ("copy_object", {"Bucket": BUCKETS[role], "Key": PREFIX + "copy",
                                 "CopySource": {"Bucket": BUCKETS[role], "Key": PREFIX + "marker"}}),
                ("create_bucket", {"Bucket": BUCKETS[role]}),
                ("delete_bucket", {"Bucket": BUCKETS[role]}),
            ):
                denied(client, operation, **kwargs)
                proof["denials"] += 1
        for operation, kwargs in (
            ("put_object", {"Body": b"denied"}), ("delete_object", {}), ("create_multipart_upload", {}),
        ):
            denied(CLIENTS["restore"], operation, Bucket=BUCKETS["restore"], Key=PREFIX + "marker", **kwargs)
            proof["denials"] += 1
        denied(CLIENTS["media"], "put_object", Bucket=BUCKETS["media"], Key=PREFIX + "public",
               Body=b"denied", ACL="public-read")
        proof["denials"] += 1
        media = b"m" * (20 * 1024 * 1024)
        CLIENTS["media"].upload_fileobj(io.BytesIO(media), BUCKETS["media"], PREFIX + "media-multipart",
                                      ExtraArgs={"ContentType": "video/mp4"})
        restored = CLIENTS["media"].get_object(Bucket=BUCKETS["media"], Key=PREFIX + "media-multipart")["Body"].read()
        assert hashlib.sha256(restored).digest() == hashlib.sha256(media).digest()
        archive = b"w" * (16 * 1024 * 1024)
        CLIENTS["backup"].put_object(Bucket=BUCKETS["backup"], Key=PREFIX + "wal-sized", Body=archive)
        restored = CLIENTS["restore"].get_object(Bucket=BUCKETS["restore"], Key=PREFIX + "wal-sized")["Body"].read()
        assert hashlib.sha256(restored).digest() == hashlib.sha256(archive).digest()
        proof.update(status="passed", media_20MiB_sha256="matched", writer_reader_16MiB_sha256="matched")
    except (BotoCoreError, ClientError, AssertionError, OSError, ValueError, KeyError) as error:
        proof["error"] = type(error).__name__
        if isinstance(error, ClientError):
            proof["s3_error_code"] = error.response["Error"]["Code"]
    finally:
        for role in ("media", "backup", "staging"):
            try:
                client, bucket = CLIENTS[role], BUCKETS[role]
                for upload in client.list_multipart_uploads(Bucket=bucket, Prefix=PREFIX).get("Uploads", []):
                    assert upload["Key"].startswith(PREFIX)
                    client.abort_multipart_upload(Bucket=bucket, Key=upload["Key"], UploadId=upload["UploadId"])
                objects = client.list_objects_v2(Bucket=bucket, Prefix=PREFIX)
                assert not objects.get("IsTruncated")
                keys = [{"Key": item["Key"]} for item in objects.get("Contents", [])]
                assert all(item["Key"].startswith(PREFIX) for item in keys)
                if keys:
                    result = client.delete_objects(Bucket=bucket, Delete={"Objects": keys})
                    assert not result.get("Errors")
                assert client.list_objects_v2(Bucket=bucket, Prefix=PREFIX)["KeyCount"] == 0
                proof["cleanup"][role] = "empty"
            except (BotoCoreError, ClientError, AssertionError, OSError, ValueError, KeyError) as error:
                proof["cleanup"][role] = type(error).__name__
                proof["status"] = "failed"
        for client in CLIENTS.values():
            client.close()
    print(json.dumps(proof), flush=True)
    raise SystemExit(0 if proof["status"] == "passed" else 1)


if __name__ == "__main__":
    main()
