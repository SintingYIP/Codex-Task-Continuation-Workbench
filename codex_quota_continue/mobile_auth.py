"""Password hashing and setup helpers for the password-protected mobile UI."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets


SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
MAX_SCRYPT_N = 1 << 20
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def generate_mobile_password(groups: int = 4, group_size: int = 4) -> str:
    """Return a random, typeable, case-sensitive password such as aB3d-eF7h-..."""

    chars = [secrets.choice(_ALPHABET) for _ in range(groups * group_size)]
    return "-".join("".join(chars[i : i + group_size]) for i in range(0, len(chars), group_size))


def hash_password(password: str) -> str:
    if not isinstance(password, str) or not password:
        raise ValueError("密码不能为空")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
        maxmem=128 * 1024 * 1024,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64encode(salt)}${_b64encode(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    if not isinstance(password, str) or not isinstance(encoded, str):
        return False
    try:
        scheme, raw_n, raw_r, raw_p, raw_salt, raw_hash = encoded.split("$")
        if scheme != "scrypt":
            return False
        n, r, p = int(raw_n), int(raw_r), int(raw_p)
        if n < 16384 or n > MAX_SCRYPT_N or n & (n - 1) or r < 1 or r > 32 or p < 1 or p > 16:
            return False
        salt = _b64decode(raw_salt)
        expected = _b64decode(raw_hash)
        if not salt or not expected or len(expected) > 128:
            return False
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
            maxmem=128 * 1024 * 1024,
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError, MemoryError, OverflowError):
        return False

