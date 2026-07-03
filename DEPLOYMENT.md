# Deploying Lexa

Lexa is production-structured: migrations, security headers, a gunicorn entrypoint, and
deploy manifests are included. This guide covers the steps to go live.

## Local development requires Python 3.11

The Docker image and CI both use `python:3.11-slim` / `python-version: "3.11"` - match that
locally too. On a newer system Python (3.13/3.14), `pip install -r requirements.txt` can
fail outright: `numpy==1.26.4` has no prebuilt wheel for very new CPython versions and
nothing to compile it with unless you have a C toolchain installed. Install 3.11 side by
side (it won't touch your system default) and use it just for this project:

```bash
# Windows: winget install --id Python.Python.3.11 -e
# then create the venv with that specific version:
py -3.11 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

## What's in the box

- `Dockerfile` + `docker-compose.yml` — container deploy (app + Postgres).
- `Procfile` — Heroku / Railway.
- `render.yaml` — Render blueprint (web service + Postgres + health check).
- `start.sh` — production entrypoint: runs `alembic upgrade head`, then gunicorn + uvicorn workers.
- `.github/workflows/ci.yml` — runs the test suite + migrations on every push/PR.

## Required production environment

Set these (never commit real secrets — `.env` is git-ignored):

```
JWT_SECRET=<long random string>
DATABASE_URL=postgresql+psycopg://USER:PASS@HOST:5432/lexa
AUTO_CREATE_TABLES=false          # schema is owned by Alembic in prod
SECURITY_HEADERS_ENABLED=true
FORCE_HTTPS=true                  # send HSTS + redirect when behind TLS
CORS_ORIGINS=https://your-domain  # NOT "*" in production
```

To enable real reasoning and live data:

```
LLM_PROVIDER=live
ANTHROPIC_API_KEY=...             # and/or OPENAI_API_KEY / GOOGLE_API_KEY
EMBEDDINGS_BACKEND=sentence_transformers   # pip install sentence-transformers
LIVE_SOURCES_ENABLED=true
LIVE_SOURCES=federal_register,courtlistener
```

`MODEL_REGISTRY` in `app/config.py` now ships real, current model ids (checked against each
provider's official pricing docs) - just add your keys above; no id changes needed unless a
provider ships a new generation. The app also now fails fast at startup if `LLM_PROVIDER=live`
is set without the key(s) its configured models need.

To enable real billing (Stripe):

```
STRIPE_SECRET_KEY=sk_live_...
STRIPE_WEBHOOK_SECRET=whsec_...
STRIPE_PRICE_PLUS=price_...       # from your Stripe product/price setup
STRIPE_PRICE_PRO=price_...
BILLING_SUCCESS_URL=https://your-domain/app?upgraded=1
BILLING_CANCEL_URL=https://your-domain/app
```

Register `https://your-domain/billing/webhook` as a webhook endpoint in the Stripe dashboard
(events: `checkout.session.completed`, `customer.subscription.updated`,
`customer.subscription.deleted`). `/billing/upgrade` (the old no-payment dev stub) stays
disabled by default regardless (`BILLING_STUB_ENABLED=false`).

To share rate limiting across more than one worker/instance:

```
REDIS_URL=redis://your-redis-host:6379/0
```

Left unset, the rate limiter is in-memory and per-process - fine for one instance, not for
the `WEB_CONCURRENCY=2` gunicorn default this project ships.

## Option A — Render (one click-ish)

1. Push the repo to GitHub.
2. In Render: New → Blueprint → pick this repo. `render.yaml` provisions a web service + Postgres,
   generates `JWT_SECRET`, and runs migrations via `start.sh`.
3. Set `CORS_ORIGINS` and any provider keys in the dashboard. Deploy.

## Option B — Docker / any container host

```bash
docker compose up --build        # local: app on :8000, Postgres on :5432
# or build and run just the app against managed Postgres:
docker build -t lexa .
docker run -p 8000:8000 --env-file .env lexa
```

The container runs `uvicorn` by default; for the migrate-then-gunicorn flow use `bash start.sh`
as the command (compose/Procfile/render already do).

## Option C — Heroku / Railway

The `Procfile` runs migrations as a `release` step and serves with gunicorn. Provision a
Postgres add-on, set the env vars above, and deploy.

## Pre-launch checklist (still on you)

- [ ] Real model API key(s) set (model ids and pricing in `MODEL_REGISTRY` are already
      current - just supply keys).
- [ ] Expand the corpus further for your jurisdiction(s) - the ingestion pipeline works
      (`scripts/ingest_courtlistener.py`) and has already added real case law, but run more
      queries/pages for your actual launch coverage, and/or enable live sources.
- [ ] Create your Stripe products/prices and set `STRIPE_*` env vars (the checkout/portal/
      webhook code is done - see above).
- [ ] `EMBEDDINGS_BACKEND=sentence_transformers` (or a provider) for quality retrieval.
- [ ] Set `REDIS_URL` if running multiple workers/instances (the code supports it; only the
      Redis instance itself is on you).
- [ ] Consider turning on `REQUIRE_EMAIL_VERIFICATION` once `EMAIL_BACKEND=smtp` is actually
      delivering mail.
- [ ] Legal/compliance review of disclaimers, data handling, and unauthorized-practice
      boundaries for your jurisdictions. **This is not something any automated tool,
      including this one, can do for you - it requires an actual licensed attorney.**
- [ ] Put a real secret manager in front of env vars; rotate `JWT_SECRET`.
- [ ] Move refresh tokens out of `localStorage` (httpOnly+SameSite cookie) before public
      launch - still open, see AUDIT.md S3.

