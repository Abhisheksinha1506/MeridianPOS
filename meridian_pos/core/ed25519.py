"""Pure-Python RFC 8032 Ed25519 signing and verification using only the standard library."""

from __future__ import annotations

import hashlib
import secrets

_Q = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _Q - 2, _Q)) % _Q
_I = pow(2, (_Q - 1) // 4, _Q)


def _inv(x: int) -> int:
    return pow(x, _Q - 2, _Q)


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * _inv(_D * y * y + 1)
    x = pow(xx, (_Q + 3) // 8, _Q)
    if (x * x - xx) % _Q != 0:
        x = (x * _I) % _Q
    if x % 2 != 0:
        x = _Q - x
    return x


_BY = (4 * _inv(5)) % _Q
_BX = _xrecover(_BY)
_B = (_BX % _Q, _BY % _Q, 1, (_BX * _BY) % _Q)


def _edwards_add(p: tuple[int, int, int, int], q: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = ((y1 - x1) * (y2 - x2)) % _Q
    b = ((y1 + x1) * (y2 + x2)) % _Q
    c = (t1 * 2 * _D * t2) % _Q
    d = (z1 * 2 * z2) % _Q
    e = b - a
    f = d - c
    g = d + c
    h = b + a
    return ((e * f) % _Q, (g * h) % _Q, (f * g) % _Q, (e * h) % _Q)


def _scalarmult(p: tuple[int, int, int, int], e: int) -> tuple[int, int, int, int]:
    res = (0, 1, 1, 0)
    cur = p
    while e > 0:
        if e & 1:
            res = _edwards_add(res, cur)
        cur = _edwards_add(cur, cur)
        e >>= 1
    return res


def _encodepoint(p: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = p
    zi = _inv(z)
    x = (x * zi) % _Q
    y = (y * zi) % _Q
    bits = y.to_bytes(32, "little")
    return bits[:-1] + bytes([bits[-1] | ((x & 1) << 7)])


def _decodepoint(s: bytes) -> tuple[int, int, int, int] | None:
    if len(s) != 32:
        return None
    y = int.from_bytes(s, "little") & ((1 << 255) - 1)
    if y >= _Q:
        return None
    x = _xrecover(y)
    if x & 1 != (s[31] >> 7):
        x = _Q - x
    p = (x, y, 1, (x * y) % _Q)
    if (y * y - x * x - 1 - _D * x * x * y * y) % _Q != 0:
        return None
    return p


def _scalar_from_seed(seed: bytes) -> tuple[int, bytes]:
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def generate_keypair() -> tuple[bytes, bytes]:
    """Return a fresh (private_seed_32, public_key_32) Ed25519 keypair."""
    seed = secrets.token_bytes(32)
    return seed, public_key_from_seed(seed)


def public_key_from_seed(seed: bytes) -> bytes:
    """Derive the 32-byte Ed25519 public key from a 32-byte private seed."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes.")
    a, _ = _scalar_from_seed(seed)
    return _encodepoint(_scalarmult(_B, a))


def sign(seed: bytes, message: bytes) -> bytes:
    """Sign message with a 32-byte Ed25519 private seed, returning a 64-byte signature."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes.")
    a, prefix = _scalar_from_seed(seed)
    pk = _encodepoint(_scalarmult(_B, a))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_enc = _encodepoint(_scalarmult(_B, r))
    h = int.from_bytes(hashlib.sha512(r_enc + pk + message).digest(), "little") % _L
    s = (r + h * a) % _L
    return r_enc + s.to_bytes(32, "little")


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify a 64-byte Ed25519 signature against a 32-byte public key."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a_pt = _decodepoint(public_key)
    r_pt = _decodepoint(signature[:32])
    s = int.from_bytes(signature[32:], "little")
    if a_pt is None or r_pt is None or s >= _L:
        return False
    h = int.from_bytes(hashlib.sha512(signature[:32] + public_key + message).digest(), "little") % _L
    left = _scalarmult(_B, s)
    right = _edwards_add(r_pt, _scalarmult(a_pt, h))
    return _encodepoint(left) == _encodepoint(right)
