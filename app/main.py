"""Lexa API entrypoint."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import MODEL_REGISTRY, TIERS, settings
from .db import init_db
from .logging_config import configure_logging, get_logger
from .ratelimit import rate_limit
from .routers import account, auth, billing, chat, meta
from .security_headers import SecurityHeadersMiddleware

configure_logging()
log = get_logger("lexa")

FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")

_KEY_SETTING = {"anthropic": "anthropic_api_key", "openai": "openai_api_key", "google": "google_api_key"}


def _validate_startup_config() -> None:
    """Fail fast on misconfiguration that would otherwise only surface on the first real
    request (or, worse, never - like emails silently not being sent)."""
    if settings.llm_provider == "live":
        used_providers = {MODEL_REGISTRY[k].provider
                          for t in TIERS.values() for k in (t.default_model, t.verifier_model)}
        missing = [_KEY_SETTING[p] for p in used_providers
                  if p in _KEY_SETTING and not getattr(settings, _KEY_SETTING[p])]
        if missing:
            raise RuntimeError(
                f"LLM_PROVIDER=live but required API key(s) not set: {', '.join(k.upper() for k in missing)}. "
                "Set them (or switch LLM_PROVIDER back to mock) before starting.")
    if settings.email_backend == "console" and settings.force_https:
        log.warning("email backend is 'console' in what looks like a production config "
                    "(FORCE_HTTPS=true) - verification and password-reset links will only "
                    "be written to the server log, never actually emailed to users. Set "
                    "EMAIL_BACKEND=smtp with real SMTP_* settings to fix this.",
                    extra={"extra_fields": {"email_backend": settings.email_backend}})


_validate_startup_config()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.auto_create_tables:
        init_db()
    try:
        from .rag.retriever import get_retriever
        get_retriever().ensure_seeded()
    except Exception as e:  # noqa: BLE001
        log.warning("retriever warmup skipped", extra={"extra_fields": {"error": str(e)}})
    yield


app = FastAPI(
    title="Lexa - Legal AI Assistant",
    description="Grounded, cited legal research with tiered models and a verification "
                "agent. Informational only - not legal advice.",
    version="1.0.0",
    lifespan=lifespan,
)
if settings.auto_create_tables:
    init_db()

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_list,
    allow_credentials=False,  # bearer-token auth; wildcard origins + credentials is invalid
    allow_methods=["*"],
    allow_headers=["*"],
)

if settings.security_headers_enabled:
    app.add_middleware(SecurityHeadersMiddleware)
if settings.force_https:
    from starlette.middleware.httpsredirect import HTTPSRedirectMiddleware
    app.add_middleware(HTTPSRedirectMiddleware)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    log.error("unhandled error", extra={"extra_fields": {"path": str(request.url.path)}}, exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


@app.get("/health", tags=["meta"])
def health():
    from .rag.live_sources import enabled_source_names
    return {"status": "ok", "provider": settings.llm_provider,
            "embeddings": settings.embeddings_backend,
            "live_sources": enabled_source_names()}


_rl = [Depends(rate_limit)]
app.include_router(auth.router, dependencies=_rl)
app.include_router(chat.router, dependencies=_rl)
app.include_router(billing.router, dependencies=_rl)
app.include_router(account.router, dependencies=_rl)
app.include_router(meta.router, dependencies=_rl)


if os.path.isdir(FRONTEND_DIR):
    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))

    # The emailed verification / password-reset links point at these two
    # paths (see routers/auth.py). They need to serve the same SPA shell as
    # "/" - the frontend JS reads the ?token= param on load and shows the
    # right flow. Without these routes the links 404.
    @app.get("/verify", include_in_schema=False)
    @app.get("/reset", include_in_schema=False)
    def auth_landing():
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))

    app.mount("/app", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
