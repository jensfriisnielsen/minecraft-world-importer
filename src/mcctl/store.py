"""The push token and a thin S3 client over it (boto3)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TOKEN_FORMAT = "mcctl-push-token/1"
TOKEN_FIELDS = ("endpoint", "region", "bucket", "access_key_id", "secret_access_key")
TOKEN_ENV = "MCCTL_PUSH_TOKEN"

# S3 error codes that mean the credentials themselves are no good.
AUTH_ERRORS = frozenset(
    {"InvalidAccessKeyId", "SignatureDoesNotMatch", "AccessDenied", "Forbidden", "403"}
)


class StoreError(Exception):
    """An S3 or token problem; `code` is the S3 error code when there is one."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code

    @property
    def auth(self) -> bool:
        return self.code in AUTH_ERRORS


# --- token ---------------------------------------------------------------------


def validate_token(token: Any) -> dict[str, str]:
    if not isinstance(token, dict) or token.get("format") != TOKEN_FORMAT:
        raise StoreError(f"not a {TOKEN_FORMAT} token")
    for key in TOKEN_FIELDS:
        if not isinstance(token.get(key), str) or not token[key]:
            raise StoreError(f"push token has no {key}")
    if not token["endpoint"].startswith("https://"):
        raise StoreError("push token endpoint must be https://")
    return token


def default_token_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "mcctl" / "push.json"


def token_path(path: str | os.PathLike | None = None) -> Path:
    return Path(path or os.environ.get(TOKEN_ENV) or default_token_path()).expanduser()


def load_token(path: str | os.PathLike | None = None) -> dict[str, str]:
    p = token_path(path)
    try:
        raw = p.read_text()
    except FileNotFoundError:
        raise StoreError(f"no push token at {p}: run 'mcctl login' first") from None
    try:
        return validate_token(json.loads(raw))
    except json.JSONDecodeError as exc:
        raise StoreError(f"{p} is not JSON") from exc


def save_token(token: dict[str, Any], path: str | os.PathLike | None = None) -> Path:
    p = token_path(path)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(token, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.chmod(p, 0o600)  # in case the file existed with looser permissions
    return p


# --- S3 ------------------------------------------------------------------------


@dataclass
class Store:
    endpoint: str
    region: str
    bucket: str
    access_key_id: str
    secret_access_key: str
    _client: Any = field(default=None, init=False, repr=False)

    @classmethod
    def from_token(cls, token: dict[str, str]) -> "Store":
        return cls(**{k: token[k] for k in TOKEN_FIELDS})

    @property
    def s3(self) -> Any:
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "s3",
                endpoint_url=self.endpoint,
                region_name=self.region,
                aws_access_key_id=self.access_key_id,
                aws_secret_access_key=self.secret_access_key,
                config=Config(signature_version="s3v4", retries={"max_attempts": 5, "mode": "standard"}),
            )
        return self._client

    def _call(self, what: str, fn, *args, **kwargs):
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            return fn(*args, **kwargs)
        except ClientError as exc:
            err = exc.response.get("Error", {})
            code = str(err.get("Code") or exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode"))
            raise StoreError(f"{what}: {code} {err.get('Message', '')}".rstrip(), code) from exc
        except BotoCoreError as exc:
            raise StoreError(f"{what}: {exc}") from exc

    def put_file(self, key: str, path: Path) -> None:
        self._call(f"upload {key}", self.s3.upload_file, str(path), self.bucket, key)

    def put_bytes(self, key: str, data: bytes) -> None:
        self._call(f"upload {key}", self.s3.put_object, Bucket=self.bucket, Key=key, Body=data)

    def get_bytes(self, key: str, max_bytes: int) -> bytes:
        obj = self._call(f"read {key}", self.s3.get_object, Bucket=self.bucket, Key=key)
        if obj.get("ContentLength", 0) > max_bytes:
            raise StoreError(f"{key} is larger than {max_bytes} bytes")
        data = obj["Body"].read(max_bytes + 1)
        if len(data) > max_bytes:
            raise StoreError(f"{key} is larger than {max_bytes} bytes")
        return data

    def download(self, key: str, path: Path, max_bytes: int) -> None:
        head = self._call(f"stat {key}", self.s3.head_object, Bucket=self.bucket, Key=key)
        if head.get("ContentLength", 0) > max_bytes:
            raise StoreError(f"{key} is larger than the manifest says")
        self._call(f"download {key}", self.s3.download_file, self.bucket, key, str(path))

    def list(self, prefix: str) -> list[str]:
        pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix)
        out: list[str] = []
        for page in self._call(f"list {prefix}", list, pages):
            out.extend(o["Key"] for o in page.get("Contents", []))
        return sorted(out)

    def delete(self, key: str) -> None:
        self._call(f"delete {key}", self.s3.delete_object, Bucket=self.bucket, Key=key)

    def presign_get(self, key: str, expires: int) -> str:
        return self._call(
            f"presign {key}",
            self.s3.generate_presigned_url,
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=expires,
        )
