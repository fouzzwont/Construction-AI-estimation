"""Optional Cloudflare R2 storage for large drawing uploads.

Vercel Functions reject request bodies above 4.5 MB, so a 100 MB PDF can never
travel through Flask on Vercel. When R2 is configured the browser uploads the
PDF directly to a private R2 bucket with a presigned PUT URL, then the app
downloads the object, runs the pipeline, and publishes the reports back to R2.

The app keeps working without R2: ``R2Storage.enabled`` is false when the
bucket, endpoint or credentials are missing, and the web UI falls back to the
normal multipart upload.
"""

from __future__ import annotations

import logging
import mimetypes
import os
from pathlib import Path
from typing import Any

from .config import Config, get_config

logger = logging.getLogger(__name__)

try:
    import boto3
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import ClientError

    HAVE_BOTO3 = True
except Exception:  # pragma: no cover - only hit when boto3 is not installed
    boto3 = None  # type: ignore[assignment]
    BotoConfig = None  # type: ignore[assignment]
    ClientError = Exception  # type: ignore[assignment,misc]
    HAVE_BOTO3 = False


class StorageError(RuntimeError):
    """Raised when R2 is requested but not usable."""


class R2Storage:
    """Thin wrapper around the S3-compatible Cloudflare R2 API."""

    def __init__(self, config: Config | None = None):
        self.cfg = config or get_config()
        self.bucket = (
            os.environ.get("R2_BUCKET") or str(self.cfg.get("storage.bucket", "") or "")
        ).strip()
        self.endpoint = (
            os.environ.get("R2_ENDPOINT") or str(self.cfg.get("storage.endpoint", "") or "")
        ).strip().rstrip("/")
        self.region = (
            os.environ.get("R2_REGION") or str(self.cfg.get("storage.region", "auto") or "auto")
        ).strip() or "auto"
        self.access_key = (
            os.environ.get("R2_ACCESS_KEY_ID")
            or os.environ.get("CAE_R2_ACCESS_KEY_ID")
            or ""
        ).strip()
        self.secret_key = (
            os.environ.get("R2_SECRET_ACCESS_KEY")
            or os.environ.get("CAE_R2_SECRET_ACCESS_KEY")
            or ""
        ).strip()
        self.prefix = (
            os.environ.get("R2_PREFIX")
            or str(self.cfg.get("storage.prefix", "construction-ai") or "")
        ).strip("/")
        self.max_upload_mb = int(self.cfg.get("storage.max_upload_mb", 100) or 100)
        self.upload_ttl = int(self.cfg.get("storage.upload_url_ttl_seconds", 3600) or 3600)
        self.download_ttl = int(self.cfg.get("storage.download_url_ttl_seconds", 3600) or 3600)
        self._client: Any = None

    # ------------------------------------------------------------------ #
    # availability
    # ------------------------------------------------------------------ #
    @property
    def enabled(self) -> bool:
        """True only when the config switch is on and all credentials exist."""
        configured = bool(self.bucket and self.endpoint and self.access_key and self.secret_key)
        return configured and bool(self.cfg.get("storage.enabled", True))

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    def client(self) -> Any:
        if not self.enabled:
            raise StorageError(
                "Cloudflare R2 is not configured. Set R2_BUCKET, R2_ENDPOINT, "
                "R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY."
            )
        if not HAVE_BOTO3:
            raise StorageError(
                "boto3 is required for R2 uploads. Install it with: pip install boto3"
            )
        if self._client is None:
            self._client = boto3.client(
                "s3",
                endpoint_url=self.endpoint,
                region_name=self.region,
                aws_access_key_id=self.access_key,
                aws_secret_access_key=self.secret_key,
                config=BotoConfig(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"},
                ),
            )
        return self._client

    # ------------------------------------------------------------------ #
    # keys
    # ------------------------------------------------------------------ #
    def _key(self, key: str) -> str:
        key = key.lstrip("/")
        return f"{self.prefix}/{key}" if self.prefix else key

    def upload_prefix(self, job_id: str) -> str:
        return self._key(f"uploads/{job_id}/")

    def upload_key(self, job_id: str, filename: str) -> str:
        return self._key(f"uploads/{job_id}/{Path(filename).name}")

    def output_key(self, job_id: str, filename: str) -> str:
        return self._key(f"outputs/{job_id}/{Path(filename).name}")

    # ------------------------------------------------------------------ #
    # presigned URLs
    # ------------------------------------------------------------------ #
    def presign_upload(self, key: str, content_type: str = "application/pdf") -> str:
        return self.client().generate_presigned_url(
            "put_object",
            Params={
                "Bucket": self.bucket,
                "Key": key,
                "ContentType": content_type,
            },
            ExpiresIn=self.upload_ttl,
        )

    def presign_download(self, key: str, filename: str | None = None) -> str:
        params: dict[str, Any] = {"Bucket": self.bucket, "Key": key}
        if filename:
            safe_name = Path(filename).name.replace('"', "")
            params["ResponseContentDisposition"] = f'attachment; filename="{safe_name}"'
        return self.client().generate_presigned_url(
            "get_object",
            Params=params,
            ExpiresIn=self.download_ttl,
        )

    # ------------------------------------------------------------------ #
    # object operations
    # ------------------------------------------------------------------ #
    def head(self, key: str) -> dict[str, Any] | None:
        """Return object metadata, or None when the key does not exist."""
        try:
            return self.client().head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:  # type: ignore[misc]
            code = ""
            try:
                code = str(exc.response.get("Error", {}).get("Code", ""))  # type: ignore[attr-defined]
            except Exception:
                pass
            if code in {"404", "NoSuchKey", "NotFound", "NoSuchBucket"}:
                return None
            raise

    def download_to(self, key: str, target: str | Path) -> Path:
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.client().download_file(self.bucket, key, str(target))
        return target

    def upload_file(
        self,
        path: str | Path,
        key: str,
        content_type: str | None = None,
    ) -> str:
        path = Path(path)
        if content_type is None:
            content_type = mimetypes.guess_type(str(path))[0]
        extra = {"ContentType": content_type} if content_type else None
        self.client().upload_file(
            str(path),
            self.bucket,
            key,
            ExtraArgs=extra,
        )
        return key

    def delete(self, key: str) -> None:
        try:
            self.client().delete_object(Bucket=self.bucket, Key=key)
        except Exception as exc:  # pragma: no cover - cleanup must never fail a job
            logger.warning("Could not delete R2 object %s: %s", key, exc)
