"""Application settings loaded from Bot_1/Engine/.env."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_FILE_PATH = Path(__file__).resolve().parent.parent / ".env"

EnvironmentName = Literal["INDIA_MAINNET"]


class Settings(BaseSettings):
    """Centralized Live configuration for the Python Trading Engine."""

    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE_PATH),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Docker Redis (isolated on 6380 so 6379 remains untouched)
    redis_url: str = Field(default="redis://127.0.0.1:6380/0")
    redis_prefix: str = Field(default="bot1")

    # Encryption key for stored Delta Exchange API secrets
    app_encryption_key: str = Field(default="")

    # FastAPI server
    engine_host: str = Field(default="127.0.0.1")
    engine_port: int = Field(default=8001)
    log_level: str = Field(default="INFO")
    allowed_origins: str = Field(default="http://localhost:3001,http://127.0.0.1:3001")
    dashboard_auth_token: str = Field(default="")

    # Multi-user registration & initial Admin migration settings
    registration_invite_code: str = Field(default="")
    initial_admin_email: str = Field(default="admin@bot1.local")
    initial_admin_password: str = Field(default="")
    initial_admin_name: str = Field(default="Admin")
    auth_token_ttl_hours: int = Field(default=168)

    # Live execution environment (Delta Exchange India Mainnet)
    active_environment: EnvironmentName = Field(default="INDIA_MAINNET")

    # Delta India Production Mainnet
    delta_india_rest_url: str = Field(default="https://api.india.delta.exchange")
    delta_india_cdn_url: str = Field(default="https://cdn.india.deltaex.org")
    delta_india_ws_public_url: str = Field(default="wss://socket.india.delta.exchange")
    delta_india_ws_private_url: str = Field(default="wss://socket.india.delta.exchange")
    delta_india_api_key: str = Field(default="")
    delta_india_api_secret: str = Field(default="")

    # Compliance & resilience
    delta_user_agent: str = Field(default="Bot1-DeltaIndia-GridEngine/1.0")
    request_timeout_seconds: float = Field(default=10.0)
    reconcile_interval_seconds: int = Field(default=15)

    # Dead-man's switch alerts
    telegram_bot_token: str = Field(default="")
    telegram_chat_id: str = Field(default="")
    alert_webhook_url: str = Field(default="")

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.allowed_origins.split(",") if o.strip()]

    def get_dashboard_auth_token(self) -> str:
        env_map = self._read_env_file_map()
        val = env_map.get("DASHBOARD_AUTH_TOKEN")
        if val is not None and val != "":
            return val
        return (os.environ.get("DASHBOARD_AUTH_TOKEN") or self.dashboard_auth_token or "").strip()

    def get_registration_invite_code(self) -> str:
        env_map = self._read_env_file_map()
        val = env_map.get("REGISTRATION_INVITE_CODE")
        if val is not None and val != "":
            return val.strip()
        return (os.environ.get("REGISTRATION_INVITE_CODE") or self.registration_invite_code or "").strip()

    def get_initial_admin_config(self) -> tuple[str, str, str]:
        env_map = self._read_env_file_map()
        email = (
            env_map.get("INITIAL_ADMIN_EMAIL")
            or os.environ.get("INITIAL_ADMIN_EMAIL")
            or self.initial_admin_email
            or "admin@bot1.local"
        ).strip().lower()
        password = (
            env_map.get("INITIAL_ADMIN_PASSWORD")
            or os.environ.get("INITIAL_ADMIN_PASSWORD")
            or self.initial_admin_password
            or ""
        ).strip()
        name = (
            env_map.get("INITIAL_ADMIN_NAME")
            or os.environ.get("INITIAL_ADMIN_NAME")
            or self.initial_admin_name
            or "Admin"
        ).strip()
        return email, password, name

    def is_multi_user_configured(self) -> bool:
        _, admin_pw, _ = self.get_initial_admin_config()
        return bool(self.get_dashboard_auth_token() or self.get_registration_invite_code() or admin_pw)

    def _read_env_file_map(self, env_path: Path | None = None) -> dict[str, str]:
        path = env_path or ENV_FILE_PATH
        out: dict[str, str] = {}
        if not path.exists():
            return out
        try:
            for raw_line in path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                cleaned = v.strip()
                if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"'", '"'}:
                    cleaned = cleaned[1:-1]
                out[k.strip()] = cleaned
        except Exception:
            pass
        return out

    def save_live_credentials_to_env(
        self, api_key: str, api_secret: str, env_path: Path | None = None
    ) -> bool:
        """Persist updated Delta Live API credentials back into Engine/.env cleanly."""
        self.delta_india_api_key = api_key
        self.delta_india_api_secret = api_secret
        path = env_path or ENV_FILE_PATH
        try:
            lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
            new_lines: list[str] = []
            wrote_key = False
            wrote_secret = False
            for ln in lines:
                stripped = ln.strip()
                if stripped.startswith("DELTA_INDIA_API_KEY="):
                    new_lines.append(f"DELTA_INDIA_API_KEY={api_key}")
                    wrote_key = True
                elif stripped.startswith("DELTA_INDIA_API_SECRET="):
                    new_lines.append(f"DELTA_INDIA_API_SECRET={api_secret}")
                    wrote_secret = True
                else:
                    new_lines.append(ln)
            if not wrote_key:
                new_lines.append(f"DELTA_INDIA_API_KEY={api_key}")
            if not wrote_secret:
                new_lines.append(f"DELTA_INDIA_API_SECRET={api_secret}")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            return True
        except Exception:
            return False

    def endpoints_for(self, env: EnvironmentName = "INDIA_MAINNET") -> dict[str, str]:
        """Resolve Delta Exchange India Live REST/WS URLs and freshest .env credentials."""
        env_map = self._read_env_file_map()
        api_key = env_map.get("DELTA_INDIA_API_KEY") or self.delta_india_api_key
        api_secret = env_map.get("DELTA_INDIA_API_SECRET") or self.delta_india_api_secret
        return {
            "rest_url": self.delta_india_rest_url,
            "cdn_url": self.delta_india_cdn_url,
            "ws_public_url": self.delta_india_ws_public_url,
            "ws_private_url": self.delta_india_ws_private_url,
            "api_key": api_key,
            "api_secret": api_secret,
        }


settings = Settings()
