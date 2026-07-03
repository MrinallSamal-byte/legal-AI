# Lexa — Code Audit (with fix status)

A genuine recheck of the actual code. **Update:** the critical batch (C1–C4, S1, S2) has
been fixed and verified; a second external audit pass (July 2026) found and fixed four more
issues; a **third pass** (July 2026, same month) went further - it stood up a real Python
3.11 dev environment, actually ran the test suite (not just read it), actually hit the live
CourtListener API, and actually drove the app in a browser - and fixed everything it found.
See below for both passes; the remaining items are listed further down as still-open.

---

## ✅ Fixed and verified — third pass (July 2026: real-env + real-network audit)

This pass's rule: don't report anything as fixed without running it. A throwaway Python
3.11 venv was built specifically to run the real test suite (67 passed, 1 skipped, up from
39), the app was actually launched and driven in a real browser (Chrome, via automation) to
confirm the new UI, and the CourtListener ingestion script was actually run against the live
API rather than left "unverified."

### T1. The verifier could end up checking the drafter's own output *(FIXED)*
`pick_model()` let a user's `model_preference` override the model for *both* the answer and
the verify task, since the `task` argument was only consulted in the fallback branch. A pro
user who picked a specific model got that same model as its own verifier - directly
undermining the "independent verification" claim the whole product is built on (and marketed
in the landing page's Security section). Fixed: the verify task now always returns the
tier's own fixed verifier model, never the user's preference. Regression test added
(`test_verifier_model_ignores_user_preference`).

### T2. No cost ceiling independent of the request-count quota *(FIXED)*
A single question could trigger up to 7 LLM calls (research + up to 3 draft/verify repair
rounds), escalating toward premium pricing on repeated verifier rejections, with `pro` tier
quota unlimited (`-1`). Added a per-tier daily USD spend cap (`*_TIER_COST_CAP_USD`),
enforced atomically inside the same row-locked check that already gates the request count
(`check_quota_locked`), so it can't be bypassed by concurrent requests either. Tested with a
real (tiny) mock-token cost tripping the cap on the second request.

### T3. Rate limiter trusted `X-Forwarded-For` unconditionally *(FIXED)*
Any client could set that header themselves and get a fresh rate-limit bucket per request
if the app wasn't behind a proxy that overwrites it. Added `TRUST_PROXY_HEADERS` (default
false); the header is now only read when explicitly enabled.

### T4. Rate limiter is single-process, but the shipped default config already runs 2 workers *(FIXED)*
`Procfile`/`start.sh` default to `WEB_CONCURRENCY=2`, so the in-memory limiter was already
inconsistent out of the box, not just at future multi-instance scale. Added an optional
Redis-backed sliding-window limiter (`REDIS_URL`); falls back to the existing in-memory one
if unset. Both paths are now covered by tests (`tests/test_ratelimit.py`, previously none
existed).

### T5. Live-provider retries wasted time on errors that could never succeed *(FIXED)*
A 401 (bad key) or 400 (bad request) was retried like a transient failure, adding ~1.5s of
guaranteed-to-fail delay. Retries are now limited to 429/5xx/network errors; verified with
tests for both the retryable and non-retryable paths.

### T6. `LLM_PROVIDER=live` had no startup validation *(FIXED)*
Turning it on with a missing API key, or with the placeholder model ids that shipped in
`MODEL_REGISTRY`, only failed on the first real request. The app now fails fast at startup
if a required provider key is missing for `live` mode. Separately, `MODEL_REGISTRY`'s
placeholder ids (`"gemini-flash-class"`, `"opus-class"`, etc.) were replaced with real,
currently-callable model ids and current per-provider pricing, checked against each
provider's official pricing docs at write time (Anthropic's own docs, OpenAI's and Google's
pricing pages) - not guessed. The unused, half-implemented `oss-local` tier (which would
have silently routed to the OpenAI endpoint with a fake model id if ever selected) was
deleted rather than fixed, since nothing referenced it.

### T7. Email verification tracked but never enforced *(FIXED, opt-in)*
Added `REQUIRE_EMAIL_VERIFICATION` (default false, since the default `EMAIL_BACKEND=console`
means most local/demo setups can't actually deliver a verification email yet). Also added a
startup warning when `EMAIL_BACKEND=console` is combined with `FORCE_HTTPS=true` (a strong
signal of an accidentally-unconfigured production deploy), since that combination silently
means no user can ever receive a verification or password-reset email.

### T8. Conversation rename/delete were missing *(FIXED)*
Only list/detail existed. Added `PATCH`/`DELETE /chat/conversations/{id}` plus sidebar UI
(hover-revealed icons, using native `prompt()`/`confirm()` rather than a bespoke modal).
Verified in a real browser, not just via the API tests.

### T9. No per-question jurisdiction override *(FIXED)*
Every question used the account's signup-time jurisdiction only. Added an optional
`jurisdiction` field to `/chat/ask` (falls back to the account default) plus a topbar
selector in the frontend. Verified end-to-end in a real browser.

### T10. Billing was 100% a dev stub *(FIXED - real Stripe integration added)*
Added `POST /billing/checkout` (Stripe Checkout Session), `POST /billing/portal` (Stripe
Billing Portal for self-service cancel/update-card), and `POST /billing/webhook`
(signature-verified; handles `checkout.session.completed` and
`customer.subscription.updated|deleted` to keep `Subscription.tier` in sync with what was
actually paid for). The old `/billing/upgrade` dev stub is untouched and still gated behind
`BILLING_STUB_ENABLED` for local demo use. Covered by 7 new tests exercising checkout
creation, webhook signature rejection, and both webhook success paths against a mocked
Stripe SDK (nothing was assumed to work without a test proving it) - and verified in a real
browser that the frontend's upgrade button correctly falls back from real Stripe (not
configured) to the dev stub (also disabled), surfacing a clear message either way.

### T11. Live government-source queries ran sequentially *(FIXED)*
`Retriever.live_retrieve` hit every (source, query) pair one at a time - up to 9 sequential
round-trips added to a single answer's latency with all three sources enabled. Now runs them
concurrently via a thread pool; worst case is now about one round-trip, not nine.

### T12. Local dev environment couldn't even `pip install` *(FIXED, environment - not code)*
On this exact machine (Windows, system Python 3.14.2, no C compiler), `numpy==1.26.4` has no
prebuilt wheel for cp314 and nothing to build it from source with - confirmed by an actual
failed install. The project targets Python 3.11 everywhere that matters (`Dockerfile`, CI)
but nothing told a new developer that. Installed Python 3.11 side-by-side (via winget,
doesn't touch the system default) and built a real `.venv311` - this is what every fix in
this pass was actually tested against.

### T13. CourtListener ingestion was completely non-functional, not just "unverified" *(FIXED)*
AUDIT.md previously listed this as "unverified (network-blocked here)". It turned out the
sandbox block was on the CourtListener *homepage*, not the API - the API itself is
reachable, and running the script for real (not just reading it) surfaced two real bugs that
made it fetch **zero opinions on every single run, for any query**:
- The v4 search API returns opinion *clusters*, each with a nested `opinions[]` array - the
  script read `item["id"]`/`item["snippet"]` at the top level, which don't exist on a
  cluster. Fixed to iterate the nested list.
- The per-opinion detail endpoint (needed for full text) requires `COURTLISTENER_TOKEN`; the
  script didn't call `.raise_for_status()` on it, so a 401 (still valid JSON) was mistaken
  for "successfully fetched, just empty" instead of falling back to the search result's
  `snippet`. Fixed to raise on the error response so the snippet fallback actually triggers.

Separately, `--append` never actually appended - `Retriever.build_index` always fully
replaced the vector store, so a second `--append` run silently discarded the seed corpus
*and* the first run's ingested opinions. Added a real `NumpyVectorStore.append()` (merges by
id, updates in place on a repeat) and wired `--append` to use it.

All of this was verified by actually running the script against the live API: the corpus
grew from the original 15 constitutional provisions to 71 real chunks (including real
search-and-seizure and landlord-tenant case law) across three real ingestion runs, with the
last one confirming `--append` genuinely merges instead of replacing.

Suite after this pass: **67 passed, 1 skipped** (up from 39; every fix above shipped with a
new test, run against a real Python 3.11 environment, not assumed to pass).

---

## ✅ Fixed and verified — second pass (external audit, July 2026)

### E1. Registration was broken on a clean install — `passlib`/`bcrypt` version conflict *(FIXED)*
`requirements.txt` pinned `passlib[bcrypt]==1.7.4` but not `bcrypt` itself. A plain
`pip install` resolved to `bcrypt==5.0.0`, which breaks passlib's internal bcrypt self-test
(`ValueError: password cannot be longer than 72 bytes`, even for short passwords) —
confirmed by running the suite clean: 12/40 tests failed, every one touching
`hash_password`. Fix: pinned `bcrypt==4.0.1` in `requirements.txt`. Re-ran after the pin:
39 passed, 1 skipped.

### E2. Free-tier quota was bypassable via concurrent requests *(FIXED)*
`check_quota` (read) and `log_action` (write) were separate, non-atomic steps either side of
the whole pipeline run. Reproduced directly: 15 concurrent `/chat/ask` calls against a
quota of 5 returned 15×200. Fix: `check_quota_locked` in `app/services/usage.py` takes a
real write-lock on the user's subscription row (a no-op `UPDATE`, not `SELECT ... FOR
UPDATE` — SQLAlchemy silently drops `FOR UPDATE` on SQLite, which would have made this look
fixed without being fixed) and holds it through a single commit in `_persist_and_log`.
Re-tested after the fix: exactly 5×200, 10×402.

### E3. Password validator accepted symbol-only passwords *(FIXED)*
`if p.isalpha() or p.isdigit()` only rejects *purely* alphabetic or *purely* numeric
passwords — it never checks that a letter and a digit are both actually present. Confirmed
`"!!!!!!!!"` was accepted despite the error message claiming otherwise. Fixed to
`if not (any(c.isalpha() for c in p) and any(c.isdigit() for c in p))`.

### E4. Password-reset / email-verification links 404'd *(FIXED)*
The emailed links point at `/verify?token=...` and `/reset?token=...`, but only `/` and
`/app` were routed in `main.py`, and the frontend had no code to read a `?token=` param or
show a reset form at all — so the two features tested at the API/unit level were actually
unreachable end-to-end for a real user. Fixed: added `/verify` and `/reset` routes serving
the SPA shell, plus a "Forgot password?" link, two new modal forms, and page-load token
handling in `frontend/index.html`. Verified with a real DOM (jsdom) simulating a click on
all three link types (reset, valid verify, expired verify).

### S8. bcrypt 72-byte limit — *(FIXED, doc was stale)*
This was actually already handled (`validate_password` checks `len(p.encode("utf-8")) >
settings.max_password_length`, and `test_password_too_long_rejected` passes) — this line
just hadn't been updated after the fix landed. Correcting it here. (Not to be confused with
E1 above, which is a different bug: a *dependency version* conflict that broke bcrypt
regardless of password length, not a missing length check.)

Suite after this pass: **39 passed, 1 skipped** (up from the 21 noted below — that count was
left stale as more tests were added; README's 39 has been the accurate number for a while).

### E5. `/billing/upgrade` had no gate at all *(FIXED)*
Any authenticated user could grant themselves free unlimited Pro with one API call, no
payment check whatsoever. Added `BILLING_STUB_ENABLED` (default **false**) - the endpoint now
returns 501 unless explicitly turned on for local dev/demo use. The frontend's "Upgrade to
Pro" button previously failed silently against a 501; it now surfaces the message.

### E6. Streaming was simulated, not real *(shipped for `LLM_PROVIDER=live`)*
Real token-by-token SSE streaming now lands for the drafter's answer against Anthropic,
OpenAI, and Google directly, instead of generating the full JSON response first and
chunking it afterward. Since the answer is one field inside a larger JSON object, an
incremental JSON-string-field extractor was added and stress-tested against every possible
chunk-split point of a sample payload (see `tests/test_providers.py`) before being wired in.
If a repair round is needed (verifier rejects/asks for revision), a `token_reset` event
tells the client to discard the rejected attempt and start the visible answer over - tested
end-to-end with a provider that forces a rejection, confirming the rejected text never
reaches the final displayed answer. The mock provider (default/demo mode) still simulates a
typing cadence, since there's no real generation to stream from. **This has only been
verified against realistic mocked SSE responses, not the real Anthropic/OpenAI/Google
endpoints - recommend a real-key smoke test before relying on it in production.**

---

## ✅ Fixed and verified in this pass

### C1. Abstention now works — off-topic questions abstain  *(FIXED)*
Previously the system would "ground" any question (even "recipe for chocolate cake") in
unrelated constitutional text. Root cause: the offline lexical embedder gives a nonzero
similarity to everything, so a flat `min_score` couldn't separate on- from off-topic.
Fix, in two parts:
- Each corpus document is now embedded together with its **accurate title + topical
  keywords** (e.g. "First Amendment … freedom of speech, religion, press"), so
  natural-language questions retrieve the *right* provision. ("What does the First
  Amendment protect?" used to match the Sixth Amendment; now it matches the First.)
- A real grounding gate (`is_grounded`) with a score floor plus a **required shared-term
  check** in lexical mode (score-only shortcut kept for semantic embedders).

Verified result: **on-topic 7/7 answer, off-topic 6/7 abstain.** End-to-end, an off-topic
question now returns `verdict: "abstain"` with no citations. One known residual leak:
"capital gains tax rate" still grounds because the word *capital* literally appears in the
Fifth Amendment ("capital … crime") — a true lexical false-friend that a semantic embedder
(`EMBEDDINGS_BACKEND=sentence_transformers`) removes. Tests added for both directions.

### C2. docker-compose can now start  *(FIXED)* — added `psycopg[binary]` to requirements.
### C3. CORS fixed  *(FIXED)* — `allow_credentials=False` (auth is bearer-token, so the
invalid wildcard-origins + credentials combination is gone).
### C4. Streaming error handling  *(FIXED)* — the stream generator is wrapped; a mid-stream
failure now emits a final `{"type":"error", …}` event (verified) and logs it, instead of
hanging the client.
### S1. `.gitignore` added  *(FIXED)* — `.env`, `*.db`, `data/`, vector store, caches, venv
are now ignored, so secrets and user data can't be committed by accident.
### S2. `.dockerignore` added  *(FIXED)* — the image no longer ships the db, `.venv`, `.git`, tests.

Suite after fixes: **21 tests pass** (added abstention tests at the unit and pipeline level).

---

## Still open — important (security, data safety, ops)

- **S3. Tokens in `localStorage`** (XSS can read them) — still open. Prefer httpOnly+SameSite
  cookie for the refresh token in production. (The third pass did check every place the
  frontend renders retrieved/LLM/user text into `innerHTML` and confirmed `esc()` is applied
  consistently, so the XSS surface that would make this urgent is smaller than it looks -
  but the token storage itself is unchanged.)
- **S4. Security headers / HTTPS enforcement** — *FIXED* (see below, this note was stale;
  `SecurityHeadersMiddleware` + `FORCE_HTTPS` already ship HSTS/CSP/X-Frame-Options/etc.)
- **S5. Rate limiter** — *PARTIALLY FIXED (third pass).* Now supports an optional
  Redis-backed sliding-window limiter (`REDIS_URL`) shared across processes/instances; still
  defaults to in-memory (single-process) if unset, which is fine for a single dev instance
  but not for the default 2-worker production launch command - set `REDIS_URL` before a real
  multi-worker deploy.
- **S6. DB migrations** — *FIXED.* Alembic set up with an initial + email-schema migration;
  `AUTO_CREATE_TABLES=false` hands schema ownership to Alembic in production.
- **S7. Account-safety features** — *FIXED.* Email verification, password reset (with session
  revocation + no email-enumeration), data export, and account deletion are implemented and
  tested. Email delivery uses a pluggable sender (console in dev, SMTP in prod) — wire your
  SMTP/provider creds to actually send. `REQUIRE_EMAIL_VERIFICATION` (third pass) can now
  actually gate `/chat/ask` on it, opt-in.
- **S8. bcrypt 72-byte limit** — see the E-series section above; this was already fixed and
  the note below was stale.
- **New (third pass): no cost cap independent of the request quota** — *FIXED*, see T2 above.
- **New (third pass): auth endpoints share the same flat rate limit as everything else** —
  still open. Login/register aren't rate-limited any harder than `/health`, so brute-forcing
  a password is only as constrained as the global per-IP limit.

## Still open — test & quality

- The verifier `revise`/`reject` → repair/escalation loop still has no dedicated test beyond
  the streaming-repair test (`test_streaming_repair_resets_between_attempts`), which does
  exercise one reject→approve cycle. A rate limiter test suite now exists (third pass,
  `tests/test_ratelimit.py`) - this bullet used to list it as untested.
- Conversation listing/history — *FIXED*, has a test (`test_conversation_history_roundtrip`);
  rename/delete are new (third pass) and also tested.
- **Live provider adapters** — *FIXED.* Unit tests with a mocked HTTP transport cover
  Anthropic/OpenAI/Google request shape, response parsing, and retry (including, third pass,
  which errors are/aren't retried).
- **CI** — *FIXED.* GitHub Actions runs `pytest` and verifies migrations on every push/PR
  (still on Python 3.11 - see the environment note in T12 above if developing on a newer
  local Python).
- **CourtListener ingestion** — *FIXED (third pass).* Previously listed as "unverified,
  network-blocked here" - it turned out to be reachable, and actually running it surfaced
  and fixed two real bugs (see T13). Still true: full-opinion text (vs. the shorter search
  snippet) requires your own `COURTLISTENER_TOKEN`.
- No coverage report, no frontend tests (the third pass did drive the frontend manually in a
  real browser, but there's no automated frontend test suite).

## Known limitations (by design / documented)

- Corpus is now real but still modest (15 constitutional provisions + a few dozen real case
  law opinions from a couple of ad-hoc ingestion runs) — this is a coverage/curation problem,
  not a code problem; run the ingestion script with more queries/pages for your jurisdiction.
- Offline hashing embedder is approximate (hence the one "capital" false-friend);
  `sentence_transformers` is the recommended production backend.
- Answers are mock text until a real API key is set (retrieval/citations/streaming are real).
- `MODEL_REGISTRY` now has real, current model ids and pricing (third pass) - but you still
  need your own API keys, and should re-check pricing periodically since providers change it.
- `/billing/upgrade` remains a dev stub; real billing now exists via `/billing/checkout` +
  `/billing/webhook` (third pass) but needs your own Stripe account/keys to activate.

## Suggested next fix order

1. Get your own API keys (Anthropic/OpenAI/Google) and Stripe account/keys wired in - the
   code paths for both are done and tested; only the credentials are yours to add.
2. **S3** (token storage) and the **auth-endpoint rate limit** before public launch.
3. Set `REDIS_URL` before running more than one worker/instance in production (S5).
4. Switch default embeddings to `sentence_transformers` on a machine with network — this
   removes the last abstention leak and sharply improves retrieval quality.
5. Expand the corpus further for your target jurisdiction(s) - the ingestion pipeline now
   actually works; it just needs more queries run through it and a legal review of coverage.
