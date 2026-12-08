"""Encryption and masking helpers for Delta Exchange API credentials."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

DEFAULT_VAULT_KEY_PATH = Path(
    os.environ.get("BOT1_VAULT_KEY_PATH")
    or str(Path(__file__).resolve().parent.parent.parent / ".bot1_vault.key")
)


def hash_password(password: str, iterations: int = 210_000) -> str:
    """Hash a user password with random 16-byte salt using PBKDF2-HMAC-SHA256."""
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.urlsafe_b64encode(salt).decode()}${base64.urlsafe_b64encode(dk).decode()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored PBKDF2-HMAC-SHA256 hash using constant-time compare."""
    if not password or not stored_hash:
        return False
    try:
        alg, raw_iters, raw_salt, raw_dk = stored_hash.split("$", 3)
        if alg != "pbkdf2_sha256":
            return False
        iterations = int(raw_iters)
        salt = base64.urlsafe_b64decode(raw_salt.encode("ascii"))
        expected_dk = base64.urlsafe_b64decode(raw_dk.encode("ascii"))
        actual_dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(actual_dk, expected_dk)
    except Exception:
        return False


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(raw: str) -> bytes:
    pad = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode((raw + pad).encode("ascii"))


class SecretVault:
    """Encrypt/decrypt API keys using Fernet symmetric encryption with persistent local key fallback."""

    def __init__(self, encryption_key: str, key_file: Path | None = DEFAULT_VAULT_KEY_PATH) -> None:
        key_bytes = self._normalize_key(encryption_key, key_file=key_file)
        self._key_bytes = key_bytes
        self._signing_key = hashlib.sha256(key_bytes + b":bot1_session_jwt").digest()
        self._fernet = Fernet(key_bytes)

    @staticmethod
    def _normalize_key(raw_key: str, key_file: Path | None = None) -> bytes:
        cleaned = (raw_key or "").strip()
        if cleaned:
            try:
                Fernet(cleaned.encode("utf-8"))
                return cleaned.encode("utf-8")
            except Exception:
                digest = hashlib.sha256(cleaned.encode("utf-8")).digest()
                return base64.urlsafe_b64encode(digest)

        # Persist auto-generated local key once so saved UI API keys stay valid across engine restarts
        if key_file is not None:
            try:
                if key_file.exists():
                    saved = key_file.read_text(encoding="utf-8").strip()
                    if saved:
                        Fernet(saved.encode("utf-8"))
                        return saved.encode("utf-8")
                generated = Fernet.generate_key()
                key_file.parent.mkdir(parents=True, exist_ok=True)
                key_file.write_text(generated.decode("utf-8"), encoding="utf-8")
                try:
                    os.chmod(key_file, 0o600)
                except OSError:
                    pass
                return generated
            except Exception:
                pass
        return Fernet.generate_key()

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        if not ciphertext:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Failed to decrypt API credential; check APP_ENCRYPTION_KEY.") from exc

    @staticmethod
    def mask_secret(secret: str) -> str:
        if not secret:
            return ""
        if len(secret) <= 6:
            return "*" * len(secret)
        return f"{secret[:3]}...{secret[-3:]}"

    def create_session_token(self, user_id: str, role: str, ttl_hours: int = 168) -> str:
        """Issue an HMAC-SHA256 signed session bearer token tied to `user_id`."""
        now_ts = int(time.time())
        payload = {
            "uid": user_id,
            "role": role,
            "iat": now_ts,
            "exp": now_ts + max(1, int(ttl_hours)) * 3600,
        }
        body = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig = _b64url_encode(hmac.new(self._signing_key, body.encode("ascii"), hashlib.sha256).digest())
        return f"b1u.{body}.{sig}"

    def verify_session_token(self, token: str) -> dict[str, object] | None:
        """Verify signed `b1u.<body_b64>.<sig_b64>` token and return claims if valid & unexpired."""
        if not token or not token.startswith("b1u."):
            return None
        try:
            _, body, sig = token.split(".", 2)
            expected_sig = _b64url_encode(
                hmac.new(self._signing_key, body.encode("ascii"), hashlib.sha256).digest()
            )
            if not hmac.compare_digest(sig, expected_sig):
                return None
            claims = json.loads(_b64url_decode(body).decode("utf-8"))
            if not isinstance(claims, dict) or not claims.get("uid"):
                return None
            if int(claims.get("exp", 0)) < int(time.time()):
                return None
            return claims
        except Exception:
            return None
