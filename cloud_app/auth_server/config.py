"""Configuration for the HTTPS Auth Relay & Admin Server."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_CLOUD_APP_ENV = Path(__file__).resolve().parent.parent / ".env.server"


class AuthServerSettings(BaseSettings):
    """Server-side environment configuration (never ship to desktop clients)."""

    model_config = SettingsConfigDict(
        env_file=(str(_CLOUD_APP_ENV), ".env.server"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Server / networking
    server_public_url: str = "http://127.0.0.1:8780"
    server_host: str = "127.0.0.1"
    server_port: int = 8780
    cookie_secure: bool = False  # Set True in production behind HTTPS
    allowed_origins: str = ""
    session_ttl_hours: int = Field(default=168, ge=1, le=720)
    oauth_state_ttl_minutes: int = Field(default=15, ge=2, le=60)

    # Storage & crypto
    db_path: Path = Path("data_cloud/auth_server.db")
    master_encryption_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    allow_ephemeral_dev_key: bool = True  # Set False in production!

    # User signup & admin bootstrap
    allow_public_signup: bool = True
    admin_bootstrap_email: str = ""
    default_daily_quota: int = Field(default=30, ge=1, le=500)
    require_https_redirects_in_prod: bool = True

    # Platform OAuth secrets (server-side ONLY)
    youtube_client_id: str = ""
    youtube_client_secret: SecretStr = Field(default_factory=lambda: SecretStr(""))
    youtube_oauth_scopes: str = (
        "https://www.googleapis.com/auth/youtube.upload "
        "https://www.googleapis.com/auth/youtube.readonly"
    )

    # Optional separate Google Sign-In for app login (openid email profile)
    google_login_client_id: str = ""
    google_login_client_secret: SecretStr = Field(default_factory=lambda: SecretStr(""))

    meta_app_id: str = ""
    meta_app_secret: SecretStr = Field(default_factory=lambda: SecretStr(""))
    meta_graph_version: str = "v27.0"
    meta_include_comments_scope: bool = False
    meta_include_business_scope: bool = False

    tiktok_client_key: str = ""
    tiktok_client_secret: SecretStr = Field(default_factory=lambda: SecretStr(""))
    tiktok_enable_direct_post_scope: bool = True

    # Portal shortcut URLs shown in Admin onboarding tracker
    google_console_url: str = "https://console.cloud.google.com/apis/credentials/consent"
    meta_roles_url: str = "https://developers.facebook.com/apps/"
    tiktok_sandbox_url: str = "https://developers.tiktok.com/apps/"

    # Optional upstream URL overrides (used in tests)
    google_auth_url: str = "https://accounts.google.com/o/oauth2/v2/auth"
    google_token_url: str = "https://oauth2.googleapis.com/token"
    youtube_api_base: str = "https://www.googleapis.com/youtube/v3"
    meta_dialog_base: str = "https://www.facebook.com"
    meta_graph_base: str = "https://graph.facebook.com"
    tiktok_auth_url: str = "https://www.tiktok.com/v2/auth/authorize/"
    tiktok_api_base: str = "https://open.tiktokapis.com"

    def redirect_uri_for(self, platform: str) -> str:
        base = self.server_public_url.rstrip("/")
        return f"{base}/oauth/{platform}/callback"
