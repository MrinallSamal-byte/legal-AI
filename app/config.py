"""Central configuration: settings, the swappable model registry, and tier policy."""
from __future__ import annotations

from dataclasses import dataclass

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    jwt_secret: str = "change-me-in-production"
    jwt_alg: str = "HS256"
    access_token_minutes: int = 30
    refresh_token_days: int = 14
    min_password_length: int = 8
    max_password_length: int = 72  # bcrypt limit

    database_url: str = "sqlite:///./lexa.db"
    auto_create_tables: bool = True   # dev convenience; set False in prod (use Alembic)
    vector_store_path: str = "./data/vectorstore"

    free_tier_quota: int = 5
    free_tier_window_hours: int = 24

    rate_limit_requests: int = 60
    rate_limit_window_seconds: int = 60

    cors_origins: str = "*"
    security_headers_enabled: bool = True
    force_https: bool = False  # set true behind TLS to send HSTS + redirect

    llm_provider: str = "mock"
    request_timeout_seconds: float = 60.0
    max_provider_retries: int = 2
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    google_api_key: str = ""

    embeddings_backend: str = "hashing"
    embeddings_model: str = "all-MiniLM-L6-v2"
    embeddings_dim: int = 256

    courtlistener_token: str = ""
    govinfo_api_key: str = ""

    # --- live government / public legal sources (fetched at query time) ---
    live_sources_enabled: bool = False           # turn on real-time gov data
    live_sources: str = "federal_register"       # comma list: federal_register, courtlistener, govinfo
    live_results_per_source: int = 5

    # --- email (verification + password reset) ---
    app_base_url: str = "http://localhost:8000"
    email_backend: str = "console"   # "console" (dev, logs) | "smtp"
    email_from: str = "no-reply@lexa.legal"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = True
    email_token_hours: int = 24

    # --- grounding / abstention thresholds (cosine sim) ---
    grounding_floor: float = 0.12    # below this top score -> abstain
    grounding_strong: float = 0.30   # at/above this -> grounded on score alone
    free_tier_allow_escalation: bool = False

    # /billing/upgrade has no payment gate - it just sets the tier directly. Off by
    # default so a real deploy can't be upgraded for free by accident; flip on only
    # for local dev/demo use until Stripe (or another processor) is wired up.
    billing_stub_enabled: bool = False

    # --- Stripe (real billing) ---
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_price_plus: str = ""
    stripe_price_pro: str = ""
    # Where Stripe Checkout sends the user back to after success/cancel.
    billing_success_url: str = "http://localhost:8000/app?upgraded=1"
    billing_cancel_url: str = "http://localhost:8000/app"

    # --- per-user daily spend caps (independent of the request-count quota) ---
    free_tier_cost_cap_usd: float = 0.50
    plus_tier_cost_cap_usd: float = 10.0
    pro_tier_cost_cap_usd: float = 50.0

    # Require a verified email before /chat/ask works. Off by default so local dev/demo
    # (console email backend) isn't blocked; turn on once EMAIL_BACKEND=smtp actually
    # delivers verification links.
    require_email_verification: bool = False

    # Trust the X-Forwarded-For header for rate limiting / client IP. Only enable this if
    # you're deployed behind a reverse proxy that overwrites (not just appends to) this
    # header - otherwise any client can spoof it and get a fresh rate-limit bucket per request.
    trust_proxy_headers: bool = False

    # Redis-backed rate limiter (shared across processes/instances). Falls back to the
    # in-memory limiter if unset - fine for a single dev process, not for production with
    # more than one worker/instance (see app/ratelimit.py).
    redis_url: str = ""

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


settings = Settings()


@dataclass(frozen=True)
class ModelSpec:
    key: str
    provider: str
    model_id: str
    input_cost: float
    output_cost: float
    context_window: int
    tier_label: str


# Real, callable model ids (checked against each provider's official pricing docs - not
# placeholders). Update these if a provider ships a new generation; input_cost/output_cost
# are USD per 1M tokens and feed the cost estimate + spend-cap checks directly, so keep them
# in sync with reality rather than approximating.
MODEL_REGISTRY: dict[str, ModelSpec] = {
    "oss-flash": ModelSpec("oss-flash", "google",    "gemini-2.5-flash-lite", 0.10, 0.40, 1_000_000, "cheap"),
    "mid":       ModelSpec("mid",       "openai",    "gpt-5.4-mini",          0.75, 4.50,   400_000, "mid"),
    "premium-a": ModelSpec("premium-a", "anthropic", "claude-opus-4-8",       5.00, 25.0, 1_000_000, "premium"),
    "premium-o": ModelSpec("premium-o", "openai",    "gpt-5.5",               5.00, 30.0,   400_000, "premium"),
}


@dataclass(frozen=True)
class TierPolicy:
    name: str
    quota: int
    window_hours: int
    default_model: str
    verifier_model: str
    allow_model_choice: bool
    cost_cap_usd: float  # per-window spend cap, independent of the request-count quota


TIERS: dict[str, TierPolicy] = {
    "free": TierPolicy("free", settings.free_tier_quota, settings.free_tier_window_hours,
                       "oss-flash", "oss-flash", allow_model_choice=False,
                       cost_cap_usd=settings.free_tier_cost_cap_usd),
    "plus": TierPolicy("plus", 100, 24, "mid", "premium-a", allow_model_choice=False,
                       cost_cap_usd=settings.plus_tier_cost_cap_usd),
    "pro":  TierPolicy("pro", -1, 24, "premium-a", "premium-o", allow_model_choice=True,
                       cost_cap_usd=settings.pro_tier_cost_cap_usd),
}
