"""S3-compatible object storage.

One backend covers AWS S3, MinIO, Backblaze B2, Cloudflare R2 and Wasabi —
set ``endpoint_url`` for anything that is not AWS.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path

from .base import StorageBackend, StoredObject, sha256_file


class S3Storage(StorageBackend):
    name = "s3"

    def __init__(
        self,
        bucket: str,
        *,
        prefix: str = "",
        endpoint_url: str | None = None,
        region_name: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        addressing_style: str = "auto",
    ) -> None:
        import boto3
        from botocore.config import Config

        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url or None,
            region_name=region_name or None,
            aws_access_key_id=access_key_id or None,
            aws_secret_access_key=secret_access_key or None,
            config=Config(
                s3={"addressing_style": addressing_style},
                retries={"max_attempts": 5, "mode": "standard"},
            ),
        )

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key}".lstrip("/") if self.prefix else key

    def put_file(self, key: str, source: Path) -> StoredObject:
        digest = sha256_file(source)
        self._client.upload_file(
            str(source),
            self.bucket,
            self._key(key),
            ExtraArgs={"Metadata": {"sha256": digest}},
        )
        return StoredObject(key=key, size=source.stat().st_size, sha256=digest)

    def put_bytes(self, key: str, payload: bytes) -> StoredObject:
        digest = hashlib.sha256(payload).hexdigest()
        self._client.put_object(
            Bucket=self.bucket,
            Key=self._key(key),
            Body=payload,
            Metadata={"sha256": digest},
        )
        return StoredObject(key=key, size=len(payload), sha256=digest)

    def get_file(self, key: str, destination: Path) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._client.download_file(self.bucket, self._key(key), str(destination))
        return destination

    def open_stream(self, key: str) -> Iterator[bytes]:
        response = self._client.get_object(Bucket=self.bucket, Key=self._key(key))
        body = response["Body"]
        try:
            while chunk := body.read(1024 * 1024):
                yield chunk
        finally:
            body.close()

    def list_prefix(self, prefix: str) -> Iterator[StoredObject]:
        paginator = self._client.get_paginator("list_objects_v2")
        full_prefix = self._key(prefix)
        strip = len(self.prefix) + 1 if self.prefix else 0
        for page in paginator.paginate(Bucket=self.bucket, Prefix=full_prefix):
            for entry in page.get("Contents", []):
                yield StoredObject(key=entry["Key"][strip:], size=entry["Size"])

    def delete_prefix(self, prefix: str) -> int:
        keys = [{"Key": self._key(obj.key)} for obj in self.list_prefix(prefix)]
        removed = 0
        for index in range(0, len(keys), 1000):
            batch = keys[index : index + 1000]
            self._client.delete_objects(Bucket=self.bucket, Delete={"Objects": batch})
            removed += len(batch)
        return removed

    def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError

        try:
            self._client.head_object(Bucket=self.bucket, Key=self._key(key))
        except ClientError:
            return False
        return True

    def check_writable(self) -> None:
        probe = ".agobackup-write-test"
        self.put_bytes(probe, b"ok")
        self._client.delete_object(Bucket=self.bucket, Key=self._key(probe))

    def copy_within(self, source_key: str, destination_key: str) -> StoredObject:
        self._client.copy_object(
            Bucket=self.bucket,
            Key=self._key(destination_key),
            CopySource={"Bucket": self.bucket, "Key": self._key(source_key)},
        )
        head = self._client.head_object(Bucket=self.bucket, Key=self._key(destination_key))
        return StoredObject(
            key=destination_key,
            size=head["ContentLength"],
            sha256=head.get("Metadata", {}).get("sha256"),
        )
