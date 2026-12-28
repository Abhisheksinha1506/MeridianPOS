"""TLS contexts and HMAC-signed manifests shared by transfer, sync, and updates."""

from __future__ import annotations

import hashlib
import hmac
import json
import ssl
from pathlib import Path
from typing import Any

from .security import SecurityError

# Connections that may wait to be accepted. Older Python versions default to 5, which resets bursts.
CONNECTION_BACKLOG = 128
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def server_tls_context(certificate: str | Path, private_key: str | Path) -> ssl.SSLContext:
    """Return a TLS 1.2+ server context. Raises FileNotFoundError that names a missing file."""
    for path in (certificate, private_key):
        if not Path(path).is_file():
            raise FileNotFoundError(f"TLS file not found: {path}")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certificate, private_key)
    return context


def client_tls_context(ca_file: str | Path | None) -> ssl.SSLContext:
    """Return a client context that checks certificate and host name against ca_file or the system store."""
    context = ssl.create_default_context(cafile=str(ca_file) if ca_file else None)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def hmac_hex(key: bytes, purpose: str, text: str) -> str:
    """Return an HMAC-SHA256 that is valid for one purpose only."""
    return hmac.new(key, f"{purpose}\n{text}".encode("utf-8"), hashlib.sha256).hexdigest()


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def sign_manifest(kind: str, payload: dict[str, Any], key: bytes) -> dict[str, Any]:
    """Wrap payload with a signature. kind stops a manifest from being used for another purpose."""
    return {"payload": payload, "signature": hmac_hex(key, f"manifest:{kind}", _canonical(payload))}


def verify_manifest(kind: str, document: Any, key: bytes) -> dict[str, Any]:
    """Return the payload of a signed manifest, or raise SecurityError."""
    payload = document.get("payload") if isinstance(document, dict) else None
    signature = document.get("signature") if isinstance(document, dict) else None
    if not isinstance(payload, dict) or not isinstance(signature, str):
        raise SecurityError("The manifest is not signed.")
    expected = hmac_hex(key, f"manifest:{kind}", _canonical(payload))
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise SecurityError("The manifest signature is not valid.")
    return payload
