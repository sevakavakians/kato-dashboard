"""
Configuration management for KATO Dashboard
"""
from typing import List
from pydantic_settings import BaseSettings
from pydantic import Field


def _repository_version() -> str:
    from pathlib import Path

    for folder in Path(__file__).resolve().parents:
        candidate = folder / "VERSION"
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8").strip() or "dev"
    return "dev"


class Settings(BaseSettings):
    """Application settings"""

    # API Configuration
    app_name: str = "KATO Dashboard API"
    # The release the image was built from (the Dockerfile sets APP_VERSION from its VERSION build
    # argument); outside an image, the repository's VERSION file
    app_version: str = Field(default_factory=lambda: _repository_version(), env="APP_VERSION")
    host: str = Field(default="0.0.0.0", env="HOST")
    port: int = Field(default=8080, env="PORT")
    log_level: str = Field(default="INFO", env="LOG_LEVEL")

    # KATO Service
    kato_api_url: str = Field(default="http://kato:8000", env="KATO_API_URL")
    # KATO's SERVICE_NAME: the suffix of every kb_id, which the dashboard strips to find a node id
    kato_service_name: str = Field(default="kato", env="KATO_SERVICE_NAME")

    # Database Connections (Read-Only)
    database_read_only: bool = Field(default=True, env="DATABASE_READ_ONLY")
    qdrant_url: str = Field(default="http://qdrant:6333", env="QDRANT_URL")
    redis_url: str = Field(default="redis://redis:6379", env="REDIS_URL")

    # ClickHouse Configuration (Hybrid Architecture)
    clickhouse_host: str = Field(default="clickhouse", env="CLICKHOUSE_HOST")
    clickhouse_http_port: int = Field(default=8123, env="CLICKHOUSE_HTTP_PORT")
    clickhouse_db: str = Field(default="kato", env="CLICKHOUSE_DB")
    clickhouse_user: str = Field(default="default", env="CLICKHOUSE_USER")
    clickhouse_password: str = Field(default="", env="CLICKHOUSE_PASSWORD")

    # Hybrid Architecture Mode (ClickHouse + Redis for patterns)
    use_hybrid_patterns: bool = Field(default=True, env="USE_HYBRID_PATTERNS")

    # ClickHouse Browser (read-only query execution)
    clickhouse_query_max_rows: int = Field(default=1000, env="CLICKHOUSE_QUERY_MAX_ROWS")
    clickhouse_query_timeout_seconds: int = Field(default=10, env="CLICKHOUSE_QUERY_TIMEOUT_SECONDS")

    # Security
    admin_username: str = Field(default="admin", env="ADMIN_USERNAME")
    admin_password: str = Field(default="changeme", env="ADMIN_PASSWORD")
    secret_key: str = Field(default="your-secret-key-change-in-production", env="SECRET_KEY")
    algorithm: str = Field(default="HS256", env="ALGORITHM")
    access_token_expire_minutes: int = Field(default=30, env="ACCESS_TOKEN_EXPIRE_MINUTES")

    # CORS
    cors_origins: str = Field(default="http://localhost:3001,http://localhost:8080", env="CORS_ORIGINS")

    @property
    def cors_origins_list(self) -> List[str]:
        """Parse CORS origins into list"""
        return [origin.strip() for origin in self.cors_origins.split(",")]

    # Cache Configuration
    cache_ttl_seconds: int = Field(default=30, env="CACHE_TTL_SECONDS")
    max_cache_size: int = Field(default=1000, env="MAX_CACHE_SIZE")

    # WebSocket Feature Flags
    websocket_enabled: bool = Field(default=True, env="WEBSOCKET_ENABLED")
    websocket_container_stats: bool = Field(default=True, env="WEBSOCKET_CONTAINER_STATS")
    websocket_session_events: bool = Field(default=True, env="WEBSOCKET_SESSION_EVENTS")
    websocket_system_alerts: bool = Field(default=True, env="WEBSOCKET_SYSTEM_ALERTS")
    websocket_selective_subscriptions: bool = Field(default=True, env="WEBSOCKET_SELECTIVE_SUBSCRIPTIONS")

    # Alert Thresholds (Phase 3)
    alert_cpu_threshold: float = Field(default=80.0, env="ALERT_CPU_THRESHOLD")
    alert_memory_threshold: float = Field(default=85.0, env="ALERT_MEMORY_THRESHOLD")
    alert_error_rate_threshold: float = Field(default=0.05, env="ALERT_ERROR_RATE_THRESHOLD")
    alert_cooldown_seconds: int = Field(default=60, env="ALERT_COOLDOWN_SECONDS")

    class Config:
        env_file = ".env"
        case_sensitive = False


# Singleton instance
_settings = None


def get_settings() -> Settings:
    """Get or create settings singleton"""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings
