# Lexa — Roadmap to a Practical, User-Ready Product

This plan turns the working backend + web app into something real users would choose and
keep using. It is ordered by **user impact first**: the earliest phases remove the reasons
a real person would bounce, the later phases deepen value and scale.

Effort key: **S** ≈ ½–1 day · **M** ≈ 2–4 days · **L** ≈ 1–2 weeks. Effort assumes one
developer and the current codebase.

---

## Where things stand today

Working and tested: auth (JWT + refresh), tiered quotas plus a per-tier daily cost cap,
cost-aware model routing with a genuinely independent verifier, the
Researcher→Drafter→Verifier reasoning pipeline, real retrieval over a growing public-domain
corpus (constitutional text + real case law, with a working ingestion pipeline to add more),
provider adapters with real model ids (key-ready), a single-page web app with conversation
history (load/continue/rename/delete) and a citation viewer, real Stripe billing
(checkout + portal + webhook) alongside the dev stub, per-question jurisdiction override,
rate limiting (in-memory or Redis-backed), structured logging, Docker. The honest gaps: it
answers via a mock until a key is added, the corpus is still modest, real billing needs your
own Stripe account, and there's no document upload or admin UX yet.

The phases below close those gaps in the order a user feels them.

---

## Recently shipped

**External audit pass (July 2026):** the `passlib`/`bcrypt` dependency conflict that broke
registration on a clean install, a free-tier quota race exploitable via concurrent requests,
a password-validation logic bug (symbol-only passwords were accepted), and the
password-reset/email-verification links, which 404'd end-to-end despite passing their API
tests (routes + frontend token handling added). `/billing/upgrade` closed by default
(`BILLING_STUB_ENABLED=false`). Streaming shipped for the live-provider path.

**Third pass (July 2026, same month) - a "make it production ready" pass**, verified against
a real Python 3.11 environment and a real browser rather than just read: fixed a bug where
the verifier could end up checking the drafter's own output (defeating independent
verification), added a per-tier daily spend cap, closed an `X-Forwarded-For` spoofing gap in
the rate limiter, added an optional Redis-backed rate limiter, stopped retrying non-transient
API errors, added startup validation for `LLM_PROVIDER=live`, replaced every placeholder
model id with a real current one (checked against official pricing docs), shipped real
Stripe billing (Checkout + portal + webhook), added conversation rename/delete and
per-question jurisdiction override (both verified in a real browser), parallelized live
government-source queries (up to 9x latency cut), and fixed two real bugs in the
CourtListener ingestion script that made it silently fetch zero opinions on every run - then
actually ran it, growing the corpus from 15 provisions to 71 real chunks. Full detail in
AUDIT.md's third-pass section; item 3 below (corpus expansion) and item 7 (jurisdiction
override) have partly shipped as a result - see their notes.

---

## Phase 1 — Make the first real session trustworthy (highest priority)

Goal: a new user asks a real question and gets a fast, believable, well-presented answer.

1. **Turn on a real model end-to-end** *(S, unblocks everything)*
   Add your API key, set `LLM_PROVIDER=live`, and put current model ids in `MODEL_REGISTRY`.
   Run a few dozen real questions and read the outputs. *User value:* the product actually
   reasons instead of returning placeholder text.

2. **Streaming responses** *(M) — ✅ shipped for `LLM_PROVIDER=live`*
   Real provider-level SSE token streaming now lands for the drafter's answer when using a
   live model (Anthropic/OpenAI/Google), instead of generating the full answer first and
   chunking it after the fact. To keep JSON-mode streaming safe to parse mid-flight, the
   drafter's answer field is extracted incrementally from the stream (reasoning and
   cited_ids still come from the completed JSON once the call finishes, unchanged). The mock
   provider (default/demo mode) still simulates a typing cadence, since there's no real
   generation to stream from. *Recommend testing against a real API key before relying on
   this in production* — it's covered by mocked-SSE tests for all three providers, but
   hasn't been exercised against the real Anthropic/OpenAI/Google streaming endpoints.
   *User value:* perceived speed is the single biggest factor in whether a chat feels alive.
   The verifier verdict and citations still attach when the stream completes, unchanged.

3. **Expand the corpus to something useful** *(M–L) — ⚠ pipeline shipped, coverage still small*
   The ingestion script (`scripts/ingest_courtlistener.py`) had two silent bugs that made it
   fetch zero opinions on every run - now fixed and actually run: the corpus has grown from
   15 constitutional provisions to 71 chunks including real search-and-seizure and
   landlord-tenant case law. Still needs a lot more queries/pages run for your actual launch
   jurisdiction(s), plus GovInfo/Federal Register coverage and a legal review of what's
   actually included. *User value:* answers stop being limited to constitutional basics.

4. **Better retrieval quality** *(M)*
   Switch `EMBEDDINGS_BACKEND` to `sentence_transformers` (or a provider embedder), add a
   reranking pass, and tune chunk size. *User value:* the right authority surfaces for
   nuanced questions, not just keyword overlaps.

5. **Citation viewer** *(S–M) — ✅ shipped*
   Click a citation → side panel shows the exact retrieved passage with the matched text
   highlighted, plus the source link and effective date. Verified working in a real browser.
   *User value:* users can verify the answer themselves in two seconds.

6. **Conversation history that works** *(S) — ✅ shipped*
   The sidebar loads a past thread and continues it; rename and delete (`PATCH`/`DELETE
   /chat/conversations/{id}`) were the missing half and now exist too, with hover-revealed
   icons in the sidebar. Verified end-to-end in a real browser. *User value:* people return
   to prior research; losing it is a dealbreaker.

7. **Jurisdiction onboarding + per-question override** *(S) — ✅ shipped*
   The signup-time jurisdiction selector already existed; the per-question override (an
   optional `jurisdiction` field on `/chat/ask` plus a topbar selector) was the missing half
   and now exists too, verified in a real browser. *User value:* law is jurisdiction-specific;
   getting this wrong makes answers misleading.

---

## Phase 2 — Make it useful for real day-to-day work

Goal: reasons to come back, and the workflows lawyers/laypeople actually need.

8. **Document upload & analysis** *(L)*
   Upload a contract/notice/lease (PDF/DOCX); Lexa extracts text, indexes it for that user,
   and answers questions about *their* document with citations to clauses. *User value:* this
   is the killer use case — "what does this contract say about termination?" beats generic Q&A.

9. **Plain-language vs. professional mode** *(S)*
   A toggle: explain like I'm not a lawyer, or give me the technical analysis with authorities.
   *User value:* serves both audiences without dumbing down or overwhelming.

10. **Guided intake for common tasks** *(M)*
    Templates that ask structured questions ("draft a demand letter", "review a lease",
    "understand a court notice") and produce a structured output. *User value:* most users
    don't know how to phrase a legal question; guide them.

11. **Export & share** *(S)*
    Export an answer (with citations and disclaimer) to PDF/DOCX/email; copy a shareable link.
    *User value:* legal research is rarely the end — people send it to a lawyer, landlord, or
    counterparty.

12. **"Find me a lawyer" handoff** *(S–M)*
    When Lexa hits the scope boundary or the user wants action, offer a clean handoff:
    a summary of their issue + prepared questions they can take to counsel (and optionally a
    referral directory). *User value:* turns the refusal moment into something helpful.

13. **Saved matters / folders** *(M)*
    Group conversations and documents by "matter" (e.g., "apartment dispute"). *User value:*
    real legal problems span many sessions and files.

---

## Phase 3 — Monetization, accounts, and trust at scale

14. **Real billing (Stripe)** *(M) — ✅ shipped, needs your own Stripe account to activate*
    `/billing/checkout` (Checkout Session), `/billing/portal` (self-service update
    card/cancel), and `/billing/webhook` (signature-verified, keeps `Subscription.tier` in
    sync with `checkout.session.completed` and `customer.subscription.updated|deleted`) all
    exist and are tested against a mocked Stripe SDK. The old `/upgrade` stub is untouched
    for local demo use. What's still on you: create the Stripe products/prices, set
    `STRIPE_SECRET_KEY`/`STRIPE_WEBHOOK_SECRET`/`STRIPE_PRICE_PLUS`/`STRIPE_PRICE_PRO`, and
    register the webhook endpoint in the Stripe dashboard. Proration is handled by Stripe's
    subscription defaults; invoices are visible via the customer portal. *User value:* a real
    upgrade path; *business value:* revenue.

15. **Usage transparency** *(S) — ⚠ quota shown, cost cap not yet surfaced*
    Remaining request quota and reset time are shown in the sidebar meter. A per-tier daily
    USD spend cap now exists server-side (independent of the request quota - see AUDIT.md
    T2) but isn't yet surfaced in the UI; the 402 error message states the cap when hit, but
    there's no "spent $X of $Y today" indicator ahead of time. *User value:* no surprise
    paywalls; people trust limits they can see.

16. **Email + verification + password reset** *(M) — ✅ backend + end-to-end flow shipped*
    Verify email on signup, password reset by email, optional 2FA. The API and the actual
    clickable email links (routing + frontend forms) both work now; 2FA is still open.
    `REQUIRE_EMAIL_VERIFICATION` can now actually gate `/chat/ask` on `email_verified` being
    true - off by default since the default `EMAIL_BACKEND=console` can't deliver a real
    email yet; turn it on once SMTP is configured. *User value:* table-stakes account safety;
    *business value:* reduces fraud and free-tier abuse.

17. **Team / org accounts** *(L, if B2B)*
    Shared workspaces, seats, role-based access, centralized billing. *User value:* law firms
    and small businesses buy per-team, not per-person.

18. **Trust & safety surface** *(S)*
    Persistent, clear disclaimer; a visible "how Lexa works" explainer (retrieval + verifier +
    abstention); a feedback button on every answer. *User value:* informed users; *and* the
    feedback feeds Phase 4 evaluation.

---

## Phase 4 — Quality, differentiation, and polish

19. **Evaluation harness + hallucination metrics** *(M, do early if you can)*
    A labeled question set; measure abstention rate, verifier catch rate, and citation
    accuracy on every change. *User value (indirect):* you can prove and improve correctness
    instead of guessing — essential for a legal tool.

20. **Answer confidence & "what I'm unsure about"** *(S)*
    Surface the verifier's reasoning and explicitly flag uncertain points. *User value:*
    calibrated trust — users know when to double-check.

21. **Follow-up suggestions & clarifying questions** *(S)*
    When a question is ambiguous, Lexa asks one sharp clarifying question before answering;
    after an answer, it offers logical next questions. *User value:* feels like a competent
    assistant, not a search box.

22. **Multi-jurisdiction / multi-language** *(L)*
    Expand corpora and prompts to more regions and languages. *User value:* reach; *and* legal
    needs are global and underserved.

23. **Mobile-first polish / PWA** *(M)*
    Make the web app installable and genuinely good on a phone. *User value:* most consumer
    legal questions happen on mobile, in the moment.

24. **Voice input / accessibility** *(S–M)*
    Speech-to-text input, screen-reader-correct markup, keyboard nav. *User value:* access for
    people who struggle to phrase legal questions in writing.

---

## Cross-cutting (do continuously, not as one phase)

- **Security:** secrets in a manager (not `.env` in prod), HTTPS/HSTS (shipped), rate-limit
  auth endpoints harder (still just the global limit - open), audit log for data access,
  encrypt sensitive content at rest, data export + deletion (GDPR/CCPA, shipped). *Legal
  content is sensitive — this is non-negotiable.*
- **Reliability/observability:** error tracking (Sentry), request tracing, per-request cost
  and latency dashboards, alerting on verifier-reject and abstention spikes.
- **Data infra:** move SQLite → Postgres, the numpy store → pgvector/Qdrant when the corpus
  grows; add DB migrations (Alembic, shipped); cache embeddings.
- **Compliance review:** have a lawyer review disclaimers, unauthorized-practice-of-law
  boundaries per jurisdiction, and your data-handling/retention policy **before** public
  launch. This gates go-live, not a "later" item - it is explicitly out of scope for an AI
  coding assistant to perform.
- **Cost controls:** per-user spend caps — *shipped* (`*_TIER_COST_CAP_USD`, enforced
  alongside the request quota); prompt/response caching for common questions and
  cheaper-model-first-with-escalation (the latter already exists via `escalate()`) are still
  open.

---

## Suggested first sprint (2 weeks, maximum user-visible payoff)

Items 5, 6, and 7 (citation viewer, conversation history, jurisdiction override) shipped in
the third audit pass. What's left to actually go live:

1. Real model on (1) — add your API key(s), set `LLM_PROVIDER=live` → 2. Smoke-test
   streaming (2) against the real endpoint (only mocked-SSE tested so far) → 3. Wire your
   Stripe account into the now-shipped billing code (14) → 4. Keep expanding the corpus (3) —
   the pipeline works now, it just needs more ingestion runs for your jurisdiction.

That sequence makes the very first session fast, believable, verifiable, and persistent —
the four things that decide whether someone comes back. Everything else builds on it.

---

## Recommended priority order at a glance

| Priority | Items | Why |
|---|---|---|
| **Now** | 1, 2, 3, 14 | Your own credentials (LLM keys, Stripe) are the only thing left blocking a real launch on items 5/6/7/14; corpus coverage (3) is the other real gap. |
| **Next** | 4, 8, 11, 15 | Real coverage + the document use case = genuine daily utility; surface the new cost cap in the UI. |
| **Then** | 16 (2FA), 19 | 2FA and measuring correctness. |
| **Later** | 9, 10, 12, 13, 17, 20–24 | Depth, differentiation, reach. |
| **Always** | Security, observability, compliance | Sensitive data + legal domain = continuous, not optional. |
