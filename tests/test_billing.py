"""Billing tests: the dev stub, and the real Stripe checkout/webhook wiring (mocked -
these don't hit stripe.com, they verify our own request handling and DB updates)."""
from __future__ import annotations

import json
import os
import tempfile

_tmp = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_tmp, 'billing.db')}"
os.environ["VECTOR_STORE_PATH"] = os.path.join(_tmp, "vs")

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app

settings.rate_limit_requests = 100_000
client = TestClient(app)


def _auth(email):
    r = client.post("/auth/register", json={"email": email, "password": "pw123456"})
    assert r.status_code == 201, r.text
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def test_checkout_disabled_without_stripe_keys(monkeypatch):
    monkeypatch.setattr(settings, "stripe_secret_key", "")
    h = _auth("nostripe@x.com")
    r = client.post("/billing/checkout", json={"tier": "pro"}, headers=h)
    assert r.status_code == 501


def test_checkout_rejects_unknown_tier(monkeypatch):
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_fake")
    monkeypatch.setattr(settings, "stripe_price_pro", "price_pro_123")
    h = _auth("badtier@x.com")
    r = client.post("/billing/checkout", json={"tier": "enterprise"}, headers=h)
    assert r.status_code == 400


def test_checkout_creates_session(monkeypatch):
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_fake")
    monkeypatch.setattr(settings, "stripe_price_pro", "price_pro_123")

    import stripe as stripe_sdk

    captured = {}
    class FakeSession:
        url = "https://checkout.stripe.com/fake"
        @staticmethod
        def create(**kwargs):
            captured.update(kwargs)
            return FakeSession()

    monkeypatch.setattr(stripe_sdk.checkout, "Session", FakeSession)

    h = _auth("checkout@x.com")
    r = client.post("/billing/checkout", json={"tier": "pro"}, headers=h)
    assert r.status_code == 200
    assert r.json()["checkout_url"] == "https://checkout.stripe.com/fake"
    assert captured["line_items"] == [{"price": "price_pro_123", "quantity": 1}]
    assert captured["metadata"]["tier"] == "pro"
    assert captured["customer_email"] == "checkout@x.com"


def test_webhook_rejects_bad_signature(monkeypatch):
    monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_fake")
    r = client.post("/billing/webhook", content=b'{"type": "x"}',
                    headers={"stripe-signature": "bad"})
    assert r.status_code == 400


def test_webhook_disabled_without_secret(monkeypatch):
    monkeypatch.setattr(settings, "stripe_webhook_secret", "")
    r = client.post("/billing/webhook", content=b"{}")
    assert r.status_code == 501


def test_webhook_checkout_completed_upgrades_tier(monkeypatch):
    monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_fake")
    h = _auth("webhookupgrade@x.com")
    me = client.get("/auth/me", headers=h).json()
    assert me["tier"] == "free"

    from app.db import SessionLocal, User
    db = SessionLocal()
    user_id = db.query(User).filter_by(email="webhookupgrade@x.com").one().id
    db.close()

    import stripe as stripe_sdk
    payload = {
        "type": "checkout.session.completed",
        "data": {"object": {
            "client_reference_id": str(user_id),
            "customer": "cus_fake123",
            "metadata": {"user_id": str(user_id), "tier": "pro"},
        }},
    }
    monkeypatch.setattr(stripe_sdk.Webhook, "construct_event", staticmethod(lambda *a, **k: payload))

    r = client.post("/billing/webhook", content=json.dumps(payload).encode(),
                    headers={"stripe-signature": "whatever"})
    assert r.status_code == 200

    me2 = client.get("/auth/me", headers=h).json()
    assert me2["tier"] == "pro"


def test_webhook_subscription_deleted_downgrades_to_free(monkeypatch):
    monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_fake")
    h = _auth("webhookdowngrade@x.com")

    from app.db import SessionLocal, Subscription, User
    db = SessionLocal()
    user = db.query(User).filter_by(email="webhookdowngrade@x.com").one()
    sub = db.query(Subscription).filter_by(user_id=user.id).one()
    sub.tier = "pro"
    sub.provider_customer_id = "cus_deleteme"
    db.commit()
    db.close()

    import stripe as stripe_sdk
    payload = {
        "type": "customer.subscription.deleted",
        "data": {"object": {"customer": "cus_deleteme", "status": "canceled"}},
    }
    monkeypatch.setattr(stripe_sdk.Webhook, "construct_event", staticmethod(lambda *a, **k: payload))

    r = client.post("/billing/webhook", content=json.dumps(payload).encode(),
                    headers={"stripe-signature": "whatever"})
    assert r.status_code == 200

    me = client.get("/auth/me", headers=h).json()
    assert me["tier"] == "free"
