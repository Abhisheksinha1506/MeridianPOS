"""TLS contexts and HMAC-signed manifests shared by transfer, sync, and updates."""

from __future__ import annotations

import hashlib
import hmac
import json
import ssl
from pathlib import Path
from typing import Any

from . import ed25519
from .security import SecurityError

# Connections that may wait to be accepted. Older Python versions default to 5, which resets bursts.
CONNECTION_BACKLOG = 128
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
ED25519_PRIVATE_PREFIX = b"ed25519-priv:"
ED25519_PUBLIC_PREFIX = b"ed25519-pub:"
ED25519_SIG_PREFIX = "ed25519:"


def generate_manifest_keypair() -> tuple[bytes, bytes]:
    """Return an (ed25519_private_key, ed25519_public_key) pair for manifest signing."""
    seed, pub = ed25519.generate_keypair()
    return ED25519_PRIVATE_PREFIX + seed.hex().encode("ascii"), ED25519_PUBLIC_PREFIX + pub.hex().encode("ascii")


def _parse_hex_key(raw: bytes, prefix: bytes, label: str) -> bytes:
    try:
        data = bytes.fromhex(raw[len(prefix) :].strip().decode("ascii"))
    except ValueError as exc:
        raise SecurityError(f"Malformed {label}.") from exc
    if len(data) != 32:
        raise SecurityError(f"Malformed {label}: expected 32 bytes.")
    return data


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
    if key.startswith(ED25519_PUBLIC_PREFIX):
        raise SecurityError("A public key cannot sign manifests; provide the Ed25519 private signing key.")
    message_text = _canonical(payload)
    if key.startswith(ED25519_PRIVATE_PREFIX):
        seed = _parse_hex_key(key, ED25519_PRIVATE_PREFIX, "Ed25519 private key")
        sig = ed25519.sign(seed, f"manifest:{kind}\n{message_text}".encode("utf-8"))
        return {"payload": payload, "signature": ED25519_SIG_PREFIX + sig.hex()}
    return {"payload": payload, "signature": hmac_hex(key, f"manifest:{kind}", message_text)}


def verify_manifest(kind: str, document: Any, key: bytes) -> dict[str, Any]:
    """Return the payload of a signed manifest, or raise SecurityError."""
    payload = document.get("payload") if isinstance(document, dict) else None
    signature = document.get("signature") if isinstance(document, dict) else None
    if not isinstance(payload, dict) or not isinstance(signature, str):
        raise SecurityError("The manifest is not signed.")
    message_text = _canonical(payload)
    if signature.startswith(ED25519_SIG_PREFIX):
        if key.startswith(ED25519_PUBLIC_PREFIX):
            pub = _parse_hex_key(key, ED25519_PUBLIC_PREFIX, "Ed25519 public key")
        elif key.startswith(ED25519_PRIVATE_PREFIX):
            pub = ed25519.public_key_from_seed(_parse_hex_key(key, ED25519_PRIVATE_PREFIX, "Ed25519 private key"))
        else:
            raise SecurityError("An Ed25519 public key is required to verify this manifest.")
        try:
            sig_bytes = bytes.fromhex(signature[len(ED25519_SIG_PREFIX) :])
        except ValueError as exc:
            raise SecurityError("The manifest signature is not valid.") from exc
        if not ed25519.verify(pub, f"manifest:{kind}\n{message_text}".encode("utf-8"), sig_bytes):
            raise SecurityError("The manifest signature is not valid.")
        return payload
    if key.startswith((ED25519_PUBLIC_PREFIX, ED25519_PRIVATE_PREFIX)):
        raise SecurityError("The manifest is not signed with Ed25519.")
    expected = hmac_hex(key, f"manifest:{kind}", message_text)
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise SecurityError("The manifest signature is not valid.")
    return payload
