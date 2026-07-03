"""Maps (tier, task, user preference) -> a concrete model key from MODEL_REGISTRY."""
from __future__ import annotations

from ..config import MODEL_REGISTRY, TIERS, settings


def pick_model(tier_name: str, task: str = "answer", preference: str | None = None) -> str:
    """Preference only ever affects the ANSWER model. The verifier must never be
    swapped to the user's chosen model - if it were, a user picking a model would make
    the verifier check the drafter's own output with the same model, defeating the
    independent-verification guarantee the whole product is built on."""
    tier = TIERS[tier_name]
    if task == "verify":
        return tier.verifier_model
    if tier.allow_model_choice and preference:
        spec = MODEL_REGISTRY.get(preference)
        if spec and spec.tier_label == "premium":
            return preference
    return tier.default_model


def escalate(tier_name: str, current_key: str) -> str | None:
    if tier_name == "free" and not settings.free_tier_allow_escalation:
        return None
    ladder = ["oss-flash", "mid", "premium-a"]
    if current_key in ladder and current_key != ladder[-1]:
        return ladder[ladder.index(current_key) + 1]
    return None
