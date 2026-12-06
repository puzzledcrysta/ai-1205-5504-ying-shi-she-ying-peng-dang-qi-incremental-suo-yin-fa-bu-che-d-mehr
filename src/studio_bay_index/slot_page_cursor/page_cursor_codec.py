from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from ..core import sha256_manifest
from .contracts import (
    PaginationCursorExpired,
    PaginationTokenMalformed,
    PaginationTokenTampered,
)

TOKEN_VERSION = 1


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def to_iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso_z(value: str) -> datetime:
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    return datetime.fromisoformat(text).astimezone(timezone.utc)


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def canonical_filter_hash(scope: str, filters: dict[str, Any]) -> str:
    """Deterministic fingerprint binding a cursor to one crew's exact filter set."""
    return sha256_manifest({"scope": scope, "filters": filters})[:24]


class PageCursorCodec:
    """Stateless opaque page-cursor codec: HMAC-SHA256 signed claims, base64url envelope."""

    def __init__(self, secret: str, ttl_seconds: int = 900) -> None:
        if not isinstance(secret, str) or not secret:
            raise ValueError("Page cursor HMAC secret must be a non-empty string")
        if ttl_seconds <= 0:
            raise ValueError("Page cursor TTL must be positive")
        self._secret = secret.encode("utf-8")
        self.ttl_seconds = ttl_seconds

    def issue(self, claims: dict[str, Any]) -> str:
        payload = dict(claims)
        payload["v"] = TOKEN_VERSION
        body = _b64encode(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        signature = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
        return f"{body}.{_b64encode(signature)}"

    def decode(self, token: str, now_utc: str | None = None) -> dict[str, Any]:
        if not token or "." not in token:
            raise PaginationTokenMalformed("Page cursor must be a signed envelope")
        body, _, sig_text = token.rpartition(".")
        try:
            expected = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
            provided = _b64decode(sig_text)
        except (ValueError, TypeError) as exc:
            raise PaginationTokenMalformed("Page cursor signature is not decodable") from exc
        if not hmac.compare_digest(expected, provided):
            raise PaginationTokenTampered("Page cursor signature verification failed")
        try:
            claims = json.loads(_b64decode(body).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PaginationTokenMalformed("Page cursor payload is not decodable") from exc
        if not isinstance(claims, dict) or claims.get("v") != TOKEN_VERSION:
            raise PaginationTokenMalformed("Unsupported page cursor version")

        try:
            expires = parse_iso_z(str(claims["expires_utc"]))
        except (KeyError, ValueError) as exc:
            raise PaginationTokenMalformed("Page cursor missing expiry claim") from exc
        reference = parse_iso_z(now_utc) if now_utc else utc_now()
        if reference >= expires:
            raise PaginationCursorExpired(expiry_utc=to_iso_z(expires))
        return claims

    def expiry_window(self, now_utc: str | None = None) -> tuple[str, str]:
        reference = parse_iso_z(now_utc) if now_utc else utc_now()
        expires = reference + timedelta(seconds=self.ttl_seconds)
        return to_iso_z(reference), to_iso_z(expires)
