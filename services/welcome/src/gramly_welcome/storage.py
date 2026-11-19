from __future__ import annotations

import asyncio
import io
import os
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path, PurePath
from time import monotonic
from typing import Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .config import Settings
from .metrics import EXTERNAL_STAGE_DURATION
from .resilience import s3_circuit

_storage_bulkhead = asyncio.Semaphore(4)
_DOWNLOAD_BUDGET_SECONDS = 20
_STORAGE_WAIT_SECONDS = 5


class StoredMedia(Protocol):
    storage_key: str
    original_name: str
    size: int


class MediaTooLargeError(ValueError):
    pass


class ObjectStorageError(RuntimeError):
    pass


class _StorageBusy(ObjectStorageError):
    pass


class ObjectStorage:
    def __init__(self, settings: Settings) -> None:
        self.bucket = settings.s3_bucket_name
        self.max_bytes = settings.media_max_bytes
        self.client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region_name,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
            config=Config(s3={"addressing_style": settings.s3_addressing_style},
                          connect_timeout=2, read_timeout=10, retries={"max_attempts": 2}),
        )

    def _download(self, media: StoredMedia, target: Path) -> None:
        deadline = monotonic() + _DOWNLOAD_BUDGET_SECONDS
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=media.storage_key)
            declared = int(response.get("ContentLength") or media.size or 0)
            if declared > self.max_bytes:
                response["Body"].close()
                raise MediaTooLargeError("Stored media exceeds the configured limit")
            total = 0
            try:
                with target.open("wb") as handle:
                    if monotonic() >= deadline:
                        raise ObjectStorageError("Object Storage download budget exceeded")
                    for chunk in response["Body"].iter_chunks(chunk_size=256 * 1024):
                        # Socket read_timeout alone does not bound a slowly streaming response.
                        if monotonic() >= deadline:
                            raise ObjectStorageError("Object Storage download budget exceeded")
                        total += len(chunk)
                        if total > self.max_bytes:
                            raise MediaTooLargeError("Stored media exceeds the configured limit")
                        handle.write(chunk)
            finally:
                response["Body"].close()
        except MediaTooLargeError:
            raise
        except (BotoCoreError, ClientError, OSError) as exc:
            raise ObjectStorageError("Object Storage request failed") from exc

    def _upload(self, key: str, body: bytes, content_type: str) -> None:
        if len(body) > self.max_bytes:
            raise MediaTooLargeError("Media exceeds the configured limit")
        try:
            self.client.upload_fileobj(
                io.BytesIO(body),
                self.bucket,
                key,
                ExtraArgs={"ContentType": content_type or "application/octet-stream"},
            )
        except (BotoCoreError, ClientError, OSError) as exc:
            raise ObjectStorageError("Object Storage upload failed") from exc

    async def upload(self, key: str, body: bytes, content_type: str) -> None:
        probe = await s3_circuit.enter()
        try:
            async with _storage_bulkhead:
                upload = asyncio.create_task(asyncio.to_thread(self._upload, key, body, content_type))
                try:
                    await asyncio.shield(upload)
                except BaseException:
                    await asyncio.gather(upload, return_exceptions=True)
                    raise
        except ObjectStorageError:
            await s3_circuit.failure(probe)
            raise
        except Exception:
            await s3_circuit.success(probe)
            raise
        else:
            await s3_circuit.success(probe)

    def _delete_many(self, keys: list[str]) -> None:
        # Curated catalog blobs are immutable shared assets, never customer media.
        # Removing a copied draft must not break the catalog or another copy.
        keys = [key for key in keys if not key.startswith("catalog/")]
        if not keys:
            return
        try:
            for offset in range(0, len(keys), 1000):
                response = self.client.delete_objects(
                    Bucket=self.bucket,
                    Delete={
                        "Objects": [{"Key": key} for key in keys[offset : offset + 1000]],
                        "Quiet": True,
                    },
                )
                if response.get("Errors"):
                    raise ObjectStorageError("Object Storage reported delete failures")
        except ObjectStorageError:
            raise
        except (BotoCoreError, ClientError, OSError) as exc:
            raise ObjectStorageError("Object Storage delete failed") from exc

    async def delete_many(self, keys: list[str]) -> None:
        probe = await s3_circuit.enter()
        try:
            async with _storage_bulkhead:
                deletion = asyncio.create_task(asyncio.to_thread(self._delete_many, keys))
                try:
                    await asyncio.shield(deletion)
                except BaseException:
                    await asyncio.gather(deletion, return_exceptions=True)
                    raise
        except ObjectStorageError:
            await s3_circuit.failure(probe)
            raise
        except Exception:
            await s3_circuit.success(probe)
            raise
        else:
            await s3_circuit.success(probe)

    @asynccontextmanager
    async def materialize(self, media: StoredMedia) -> AsyncIterator[Path]:
        probe = await s3_circuit.enter()
        suffix = PurePath(media.original_name or "media.bin").suffix[:16]
        descriptor, raw_path = tempfile.mkstemp(prefix="welcome-", suffix=suffix, dir="/tmp")
        os.close(descriptor)
        path = Path(raw_path)
        try:
            try:
                started = monotonic()
                result = "error"
                try:
                    await asyncio.wait_for(_storage_bulkhead.acquire(), _STORAGE_WAIT_SECONDS)
                    result = "ok"
                except TimeoutError as exc:
                    raise _StorageBusy("Object Storage capacity is busy") from exc
                finally:
                    EXTERNAL_STAGE_DURATION.labels("storage_wait", "download", result).observe(monotonic()-started)
                try:
                    started, result = monotonic(), "error"
                    download = asyncio.create_task(asyncio.to_thread(self._download, media, path))
                    try:
                        await asyncio.shield(download)
                        result = "ok"
                    except BaseException:
                        # A cancelled thread keeps writing; retain its slot and file until it exits.
                        await asyncio.gather(download, return_exceptions=True)
                        raise
                    finally:
                        EXTERNAL_STAGE_DURATION.labels("storage_io", "download", result).observe(monotonic()-started)
                finally:
                    _storage_bulkhead.release()
            except _StorageBusy:
                await s3_circuit.success(probe)
                raise
            except ObjectStorageError:
                await s3_circuit.failure(probe)
                raise
            except Exception:
                await s3_circuit.success(probe)
                raise
            else:
                await s3_circuit.success(probe)
            yield path
        finally:
            path.unlink(missing_ok=True)
