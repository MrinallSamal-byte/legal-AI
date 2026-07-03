"""Quota checking and usage logging."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..config import TIERS
from ..db import Subscription, UsageLog, utcnow


@dataclass
class QuotaCheck:
    allowed: bool
    used: int
    quota: int
    tier_name: str
    spent_usd: float = 0.0
    cost_cap_usd: float = 0.0
    reason: str = ""  # "" | "quota" | "cost_cap" - which limit blocked the request


def tier_for(db: Session, user_id: int) -> str:
    sub = db.query(Subscription).filter_by(user_id=user_id).one_or_none()
    return sub.tier if sub else "free"


def check_quota(db: Session, user_id: int) -> tuple[bool, int, int]:
    """Read-only quota check with no locking. Safe for display purposes (e.g.
    reporting remaining quota after a request has already completed and
    committed). Do NOT use this to gate a new pipeline run - concurrent callers
    can all pass the same check before any of them has logged usage. Use
    check_quota_locked for that."""
    tier = TIERS[tier_for(db, user_id)]
    if tier.quota < 0:
        return True, 0, -1
    window_start = utcnow() - dt.timedelta(hours=tier.window_hours)
    used = (db.query(func.count(UsageLog.id))
            .filter(UsageLog.user_id == user_id, UsageLog.created_at >= window_start)
            .scalar()) or 0
    return used < tier.quota, used, tier.quota


def check_quota_locked(db: Session, user_id: int) -> QuotaCheck:
    """Atomically checks quota AND the tier's daily spend cap by taking a write-lock
    on the user's subscription row for the rest of the caller's transaction. The caller
    MUST commit (after writing the UsageLog row for this request) or rollback promptly
    once the pipeline finishes, since the lock is held until then - this is what closes
    the check-then-log race where concurrent requests could all pass the count check
    before any of them had committed a usage row. Concurrent requests from the SAME user
    will serialize (the second waits for the first's transaction to end); different
    users are unaffected, since they lock different rows.

    Deliberately uses a real UPDATE (a no-op "set tier = tier" touch) rather
    than SELECT ... FOR UPDATE: SQLAlchemy silently drops FOR UPDATE on
    dialects that don't support it, and SQLite (used in dev/tests) is one of
    them, which would make this look correct while doing nothing. An actual
    write reliably takes a lock on every backend, including SQLite's
    whole-database write lock and Postgres's row-level lock.
    """
    touched = (db.query(Subscription)
               .filter_by(user_id=user_id)
               .update({"tier": Subscription.tier}, synchronize_session=False))
    if touched == 0:
        tier = TIERS["free"]
        return QuotaCheck(True, 0, tier.quota, "free", 0.0, tier.cost_cap_usd)
    tier_name = db.query(Subscription.tier).filter_by(user_id=user_id).scalar()
    tier = TIERS[tier_name]
    window_start = utcnow() - dt.timedelta(hours=tier.window_hours)
    spent = (db.query(func.coalesce(func.sum(UsageLog.cost_estimate), 0.0))
             .filter(UsageLog.user_id == user_id, UsageLog.created_at >= window_start)
             .scalar()) or 0.0
    if tier.cost_cap_usd > 0 and spent >= tier.cost_cap_usd:
        used_for_display = 0
        if tier.quota >= 0:
            used_for_display = (db.query(func.count(UsageLog.id))
                                .filter(UsageLog.user_id == user_id,
                                        UsageLog.created_at >= window_start)
                                .scalar()) or 0
        return QuotaCheck(False, used_for_display, tier.quota, tier_name, spent,
                          tier.cost_cap_usd, reason="cost_cap")
    if tier.quota < 0:
        return QuotaCheck(True, 0, -1, tier_name, spent, tier.cost_cap_usd)
    used = (db.query(func.count(UsageLog.id))
            .filter(UsageLog.user_id == user_id, UsageLog.created_at >= window_start)
            .scalar()) or 0
    allowed = used < tier.quota
    return QuotaCheck(allowed, used, tier.quota, tier_name, spent, tier.cost_cap_usd,
                      reason="" if allowed else "quota")


def log_action(db: Session, user_id: int, model_used: str, tokens_in: int, tokens_out: int,
               cost_estimate: float, verdict: str = "", action_type: str = "ask",
               commit: bool = True) -> None:
    db.add(UsageLog(user_id=user_id, action_type=action_type, model_used=model_used,
                    verdict=verdict, tokens_in=tokens_in, tokens_out=tokens_out,
                    cost_estimate=cost_estimate))
    if commit:
        db.commit()
