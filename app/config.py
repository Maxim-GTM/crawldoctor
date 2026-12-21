"""Configuration settings for the CrawlDoctor application."""
import os
from typing import Optional
from pydantic_settings import BaseSettings
from pydantic import Field


class Settings(BaseSettings):
    """Application configuration settings."""
    
    # Application
    app_name: str = Field(default="CrawlDoctor", description="Application name")
    app_version: str = Field(default="1.1.0", description="Application version")
    debug: bool = Field(default=False, description="Debug mode")
    environment: str = Field(default="production", description="Environment")
    
    # API Configuration
    api_host: str = Field(default="0.0.0.0", description="API host")
    api_port: int = Field(default=8000, description="API port")
    api_prefix: str = Field(default="/api/v1", description="API prefix")
    
    # Database
    database_url: str = Field(
        default="postgresql://user:password@localhost:5432/crawldoctor",
        description="Database URL"
    )
    database_pool_size: int = Field(default=30, description="Database pool size")
    database_max_overflow: int = Field(default=20, description="Database max overflow")
    database_async_driver: str = Field(
        default="psycopg",
        description="Async DB driver: 'psycopg' (psycopg3/libpq — works through Fly's PG proxy) or 'asyncpg'",
    )
    database_statement_timeout: int = Field(default=30000, description="Statement timeout in milliseconds (30 seconds)")
    database_pool_timeout: int = Field(default=60, description="Connection pool timeout in seconds")
    
    # Redis (optional - can use memory:// for in-memory caching)
    redis_url: str = Field(
        default="memory://localhost",
        description="Redis URL or memory:// for in-memory cache"
    )
    redis_ttl: int = Field(default=3600, description="Redis TTL in seconds")

    # RabbitMQ (optional - falls back to direct DB writes when disabled)
    rabbitmq_url: str = Field(
        default="amqp://guest:guest@localhost:5672/",
        description="RabbitMQ AMQP URL"
    )
    rabbitmq_enabled: bool = Field(default=False, description="Enable RabbitMQ-backed ingestion pipeline")
    rabbitmq_max_retries: int = Field(default=3, description="Max consumer retry attempts before routing to DLQ")
    rabbitmq_prefetch_count: int = Field(default=10, description="Consumer prefetch count")
    
    # Security
    secret_key: str = Field(
        default="your-secret-key-change-this-in-production",
        description="Secret key for JWT tokens"
    )
    algorithm: str = Field(default="HS256", description="JWT algorithm")
    access_token_expire_minutes: int = Field(
        default=30,
        description="Access token expiration in minutes"
    )
    admin_username: str = Field(default="admin", description="Admin username")
    admin_password: str = Field(default="admin123", description="Admin password")
    admin_email: str = Field(default="admin@crawldoctor.com", description="Admin email")
    admin_password_reset_on_boot: bool = Field(
        default=False,
        description=(
            "Force the admin password back to admin_password on every container boot. "
            "Off by default so in-app password changes survive restarts; turn on "
            "temporarily to recover a locked-out admin account."
        ),
    )
    allow_password_login: bool = Field(
        default=False,
        description=(
            "Break-glass: re-enable username/password sign-in (POST /auth/login, PUT /auth/password). "
            "Off by default; people sign in through the GTM Hub."
        ),
    )

    # GTM Hub single sign-on. These are shared by every app behind the hub, so
    # they are read without the CRAWLDOCTOR_ prefix.
    hub_url: str = Field(
        default="https://hub.agitracker.io",
        validation_alias="HUB_URL",
        description="GTM Hub base URL",
    )
    hub_internal_url: str = Field(
        default="",
        validation_alias="HUB_INTERNAL_URL",
        description="GTM Hub base URL for the server-side access checks only; empty means hub_url",
    )
    hub_service_token: str = Field(
        default="",
        validation_alias="HUB_SERVICE_TOKEN",
        description=(
            "The hub's SSO_SERVICE_TOKEN: lets this server ask whether the owner of a personal API key "
            "(X-API-Key) still has access. Without it those keys answer 503"
        ),
    )
    app_public_url: str = Field(
        default="https://crawldoctor.agitracker.io",
        validation_alias="APP_PUBLIC_URL",
        description="Public URL of this dashboard; the hub sends people back here after sign-in",
    )
    hub_app_slug: str = Field(
        default="crawldoctor",
        validation_alias="HUB_APP_SLUG",
        description="This app's slug in the GTM Hub",
    )
    hub_sso_disabled: bool = Field(
        default=False,
        validation_alias="HUB_SSO_DISABLED",
        description="Local development only: skip the hub and treat everyone as a local admin",
    )

    # Rate Limiting
    rate_limit_requests: int = Field(default=1000, description="Rate limit requests per minute")
    rate_limit_window: int = Field(default=60, description="Rate limit window in seconds")
    
    # CORS
    cors_origins: list[str] = Field(
        default=["http://localhost:3000", "https://yourdomain.com"],
        description="CORS allowed origins"
    )
    
    # GeoIP
    geoip_database_path: Optional[str] = Field(
        default=None,
        description="Path to GeoIP2 database file"
    )
    
    # Tracking Configuration
    pixel_cache_ttl: int = Field(default=86400, description="Pixel cache TTL in seconds")
    max_referrer_length: int = Field(default=2000, description="Max referrer URL length")
    max_user_agent_length: int = Field(default=500, description="Max user agent length")
    max_page_url_length: int = Field(default=2000, description="Max page URL length")

    # Event batching (high volume)
    event_batch_enabled: bool = Field(default=True, description="Enable event batch inserts")
    event_batch_size: int = Field(default=200, description="Batch size for event inserts")
    event_batch_max_delay_ms: int = Field(default=250, description="Max delay before flushing batch")
    event_batch_max_queue: int = Field(default=5000, description="Max pending events in memory queue")

    # Postgres partitioning
    event_partition_days_ahead: int = Field(default=2, description="Create event partitions ahead of time")
    event_partition_days_back: int = Field(default=1, description="Create event partitions for recent past days")
    
    # Analytics
    analytics_batch_size: int = Field(default=1000, description="Analytics batch processing size")
    analytics_export_batch_size: int = Field(default=2000, description="Export batch size for CSV generation")
    analytics_retention_days: int = Field(default=365, description="Data retention in days")
    analytics_export_timeout: int = Field(default=600, description="Export timeout in seconds")
    summary_backfill_interval_minutes: int = Field(default=5, description="Background sweep interval (minutes)")
    summary_backfill_days: int = Field(default=30, description="Watermark fallback lookback window (days)")
    
    # Monitoring
    enable_metrics: bool = Field(default=True, description="Enable Prometheus metrics")
    metrics_port: int = Field(default=8001, description="Metrics server port")

    # API Keys for external service access
    export_api_keys: list[str] = Field(
        default=[],
        description="List of API keys for external service access to exports"
    )
    export_api_enabled: bool = Field(default=True, description="Enable external API access to exports")

    # IP Enrichment (ipapi.is)
    ip_enrichment_enabled: bool = Field(default=True, description="Enable IP enrichment")
    ip_enrichment_api_key: Optional[str] = Field(
        default=None,
        description=(
            "ipapi.is API key. A free account gives 1,000 lookups a day with company domain, type "
            "and network flags. Without a key: 30 lookups a day per server IP, company name only"
        ),
    )
    ip_enrichment_daily_limit: int = Field(default=1000, description="Max lookups per UTC day (capped at 25 without a key)")
    ip_enrichment_batch_size: int = Field(default=40, description="IPs per enrichment run")
    ip_enrichment_ttl_days: int = Field(default=30, description="Days before re-enriching an IP")
    ip_enrichment_max_rps: float = Field(default=1.0, description="Max API requests per second")
    ip_enrichment_lookback_days: int = Field(default=30, description="Only enrich IPs of visitors seen this recently")
    ip_enrichment_retry_base_minutes: int = Field(
        default=60, description="Wait after a transient error; doubles per consecutive error, up to 7 days"
    )
    ip_enrichment_priority_paths: list[str] = Field(
        default=["/pricing", "/enterprise", "/book-a-demo", "/contact"],
        description="Visitors of these pages are enriched first (after leads); matched as path segments",
    )
    ip_enrichment_max_attempts: int = Field(
        default=3, description="Unused: transient errors now retry with backoff. Kept so existing env files load"
    )
    ip_enrichment_interval_minutes: int = Field(default=60, description="Incremental enrichment job interval (minutes)")

    # Tracking ingestion
    tracking_allowed_domains: list[str] = Field(
        default=["getmaxim.ai", "getbifrost.ai", "maxim-articles.ghost.io"],
        description=(
            "Only record events from pages on these hosts or their subdomains, on the default port. "
            "An empty list accepts every page"
        ),
    )
    # Claude, through the GTM Hub (/api/mcp). Its reports run apart from website tracking: their own
    # threads and database connections, a few at a time per app worker, each statement time-limited.
    mcp_max_concurrent_calls: int = Field(default=2, description="Claude reports running at once per app worker")
    mcp_queue_seconds: float = Field(default=15, description="How long a Claude call waits for its turn before it is refused")
    mcp_statement_timeout_ms: int = Field(default=15000, description="Statement timeout for Claude's queries (milliseconds)")
    mcp_export_link_minutes: int = Field(default=15, description="How long an export link from Claude works")

    maxdar_database_url: Optional[str] = Field(
        default=None,
        description=(
            "Read-only Postgres URL of maxdar, where every demo and enterprise form submission "
            "lands. sync_maxdar_leads copies the ones the tracker missed. Unset turns it off"
        ),
    )

    class Config:
        env_file = ".env"
        env_prefix = "CRAWLDOCTOR_"


# Global settings instance
settings = Settings()
