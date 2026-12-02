"""Encryption and masking helpers for Delta Exchange API credentials."""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

DEFAULT_VAULT_KEY_PATH = Path(__file__).resolve().parent.parent.parent / ".bot1_vault.key"


class SecretVault:
    """Encrypt/decrypt API keys using Fernet symmetric encryption with persistent local key fallback."""

    def __init__(self, encryption_key: str, key_file: Path | None = DEFAULT_VAULT_KEY_PATH) -> None:
        key_bytes = self._normalize_key(encryption_key, key_file=key_file)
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
