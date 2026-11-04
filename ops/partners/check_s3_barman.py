"""Child of check_s3_broker.py: actual Barman cloud operations on synthetic local data."""
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
from pathlib import Path

import boto3
import botocore
import s3transfer
from barman import __version__
from barman.cloud import CloudUploadController
from barman.cloud_providers.aws_s3 import S3CloudInterface


def interface(settings, role, bucket):
    identity, credential = settings[role]
    os.environ.update(AWS_ACCESS_KEY_ID=identity, AWS_SECRET_ACCESS_KEY=credential,
                      AWS_DEFAULT_REGION="us-east-1", AWS_CA_BUNDLE=settings["ca"],
                      AWS_REQUEST_CHECKSUM_CALCULATION="when_required")
    return S3CloudInterface(f"s3://{bucket}/cnpg/gramly-partners", jobs=1, endpoint_url=settings["endpoint"])


def main():
    assert (__version__, boto3.__version__, botocore.__version__, s3transfer.__version__) == (
        "3.19.1", "1.43.56", "1.43.56", "0.19.2"), "Use the installed plugin0.14 S3 dependency versions"
    settings = json.load(sys.stdin)
    assert settings["endpoint"].startswith("https://127.0.0.1:")
    writer = interface(settings, "backup", "partners-backup-write")
    assert writer.s3.meta.client.meta.config.request_checksum_calculation == "when_required"
    assert writer.s3.meta.client.meta.config.response_checksum_validation == "when_supported"
    writer.test_connectivity()
    content = b"b" * (24 * 1024 * 1024)
    controller = CloudUploadController(writer, "cnpg/gramly-partners/synthetic", 10 << 30, None)
    assert controller.chunk_size == 5 << 20
    controller.add_fileobj("synthetic", io.BytesIO(content), "data", "synthetic.bin")
    controller.close()
    plain = b"p" * (20 * 1024 * 1024)
    writer.upload_fileobj(io.BytesIO(plain), "cnpg/gramly-partners/synthetic/plain")
    reader = interface(settings, "restore", "partners-backup-read")
    assert "cnpg/gramly-partners/synthetic/data.tar" in list(reader.list_bucket("cnpg/gramly-partners/synthetic/"))
    with tempfile.TemporaryDirectory(prefix="partners-s3-barman-download-") as directory:
        archive = Path(directory) / "data.tar"
        reader.download_file("cnpg/gramly-partners/synthetic/data.tar", str(archive), decompress=None)
        with tarfile.open(archive) as tar:
            restored = tar.extractfile("synthetic.bin").read()
        assert hashlib.sha256(restored).digest() == hashlib.sha256(content).digest()
        destination = Path(directory) / "plain"
        reader.download_file("cnpg/gramly-partners/synthetic/plain", str(destination), decompress=None)
        assert hashlib.sha256(destination.read_bytes()).digest() == hashlib.sha256(plain).digest()
    writer.delete_objects(["cnpg/gramly-partners/synthetic/data.tar", "cnpg/gramly-partners/synthetic/plain"])
    writer.close()
    reader.close()
    print(json.dumps({"barman": __version__, "boto3": boto3.__version__, "botocore": botocore.__version__,
                      "s3transfer": s3transfer.__version__, "archive_multipart": "24MiB/5MiB chunks",
                      "plain_put": "20MiB", "roundtrip_sha256": "matched", "response_checksums": "when_supported"}))


if __name__ == "__main__":
    main()
