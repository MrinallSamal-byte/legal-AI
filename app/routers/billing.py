"""Subscription management: tier info, the legacy dev-stub upgrade, and real Stripe
billing (Checkout + customer portal + webhook)."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..config import TIERS, settings
from ..db import Subscription, User, get_db
from ..logging_config import get_logger

router = APIRouter(prefix="/billing", tags=["billing"])
log = get_logger("lexa.billing")


class UpgradeIn(BaseModel):
    tier: str


class CheckoutIn(BaseModel):
    tier: str


def _stripe():
    import stripe
    stripe.api_key = settings.stripe_secret_key
    return stripe


@router.get("/tiers")
def list_tiers():
    return {n: {"quota": t.quota, "window_hours": t.window_hours,
                "default_model": t.default_model, "model_choice": t.allow_model_choice}
            for n, t in TIERS.items()}


@router.post("/upgrade")
def upgrade(body: UpgradeIn, user: User = Depends(get_current_user),
            db: Session = Depends(get_db)):
    if not settings.billing_stub_enabled:
        raise HTTPException(501, "Billing isn't connected yet. This dev/demo-only endpoint "
                            "is disabled (set BILLING_STUB_ENABLED=true for local testing, "
                            "or use /billing/checkout with Stripe configured for real billing).")
    if body.tier not in ("free", "plus", "pro"):
        raise HTTPException(400, "tier must be free, plus, or pro")
    sub = db.query(Subscription).filter_by(user_id=user.id).one()
    sub.tier = body.tier
    db.commit()
    return {"tier": sub.tier, "note": "DEV stub - wire to Stripe webhook for real billing"}


@router.post("/checkout")
def create_checkout(body: CheckoutIn, user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    """Start a real Stripe subscription purchase. Requires STRIPE_SECRET_KEY and a
    STRIPE_PRICE_* id for the requested tier to be configured."""
    if not settings.stripe_secret_key:
        raise HTTPException(501, "Real billing isn't configured. Set STRIPE_SECRET_KEY, "
                            "STRIPE_PRICE_PLUS/STRIPE_PRICE_PRO, and STRIPE_WEBHOOK_SECRET.")
    price_id = {"plus": settings.stripe_price_plus, "pro": settings.stripe_price_pro}.get(body.tier)
    if not price_id:
        raise HTTPException(400, "tier must be 'plus' or 'pro', with a configured Stripe price id")
    stripe = _stripe()
    sub = db.query(Subscription).filter_by(user_id=user.id).one()
    kwargs = dict(
        mode="subscription",
        line_items=[{"price": price_id, "quantity": 1}],
        client_reference_id=str(user.id),
        metadata={"user_id": str(user.id), "tier": body.tier},
        success_url=settings.billing_success_url,
        cancel_url=settings.billing_cancel_url,
    )
    if sub.provider_customer_id:
        kwargs["customer"] = sub.provider_customer_id
    else:
        kwargs["customer_email"] = user.email
    session = stripe.checkout.Session.create(**kwargs)
    return {"checkout_url": session.url}


@router.post("/portal")
def billing_portal(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """A Stripe-hosted page where an existing customer can update their card, see
    invoices, or cancel."""
    if not settings.stripe_secret_key:
        raise HTTPException(501, "Real billing isn't configured.")
    sub = db.query(Subscription).filter_by(user_id=user.id).one()
    if not sub.provider_customer_id:
        raise HTTPException(400, "No billing account yet - upgrade first.")
    stripe = _stripe()
    session = stripe.billing_portal.Session.create(
        customer=sub.provider_customer_id, return_url=settings.billing_cancel_url)
    return {"portal_url": session.url}


@router.post("/webhook", include_in_schema=False)
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    if not settings.stripe_webhook_secret:
        raise HTTPException(501, "Stripe webhook not configured.")
    stripe = _stripe()
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")
    try:
        event = stripe.Webhook.construct_event(payload, sig, settings.stripe_webhook_secret)
    except (ValueError, stripe.error.SignatureVerificationError) as e:
        log.warning("stripe webhook rejected", extra={"extra_fields": {"error": str(e)}})
        raise HTTPException(400, "Invalid webhook payload/signature") from e

    etype = event["type"]
    obj = event["data"]["object"]

    if etype == "checkout.session.completed":
        meta = obj.get("metadata") or {}
        user_id = obj.get("client_reference_id") or meta.get("user_id")
        tier = meta.get("tier")
        customer_id = obj.get("customer")
        if user_id and tier in ("plus", "pro"):
            sub = db.query(Subscription).filter_by(user_id=int(user_id)).one_or_none()
            if sub:
                sub.tier = tier
                sub.status = "active"
                if customer_id:
                    sub.provider_customer_id = customer_id
                db.commit()

    elif etype in ("customer.subscription.updated", "customer.subscription.deleted"):
        customer_id = obj.get("customer")
        sub = db.query(Subscription).filter_by(provider_customer_id=customer_id).one_or_none()
        if sub:
            status_ = obj.get("status")
            if etype == "customer.subscription.deleted" or status_ in (
                    "canceled", "unpaid", "incomplete_expired"):
                sub.tier = "free"
                sub.status = "canceled"
            else:
                items = ((obj.get("items") or {}).get("data") or [{}])
                price_id = (items[0].get("price") or {}).get("id") if items else None
                tier_by_price = {settings.stripe_price_plus: "plus", settings.stripe_price_pro: "pro"}
                if price_id in tier_by_price:
                    sub.tier = tier_by_price[price_id]
                sub.status = status_ or sub.status
            period_end = obj.get("current_period_end")
            if period_end:
                sub.current_period_end = dt.datetime.fromtimestamp(period_end, tz=dt.timezone.utc)
            db.commit()
    else:
        log.info("unhandled stripe event", extra={"extra_fields": {"type": etype}})

    return {"received": True}
