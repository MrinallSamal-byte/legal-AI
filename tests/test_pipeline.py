"""Pipeline tests: grounded, cited, disclaimed answers and tier-aware model choice."""
from __future__ import annotations

import os
import tempfile

os.environ.setdefault("VECTOR_STORE_PATH", os.path.join(tempfile.mkdtemp(), "vs"))

from app.services.agents import run_pipeline
from app.services.llm_providers import MockProvider


def test_pipeline_grounded_and_cited():
    res = run_pipeline(MockProvider(), "What does the First Amendment protect?", "US", "free")
    assert res.answer
    assert "not legal advice" in res.answer.lower()
    assert res.citations and res.citations[0]["source_url"].startswith("https://")
    assert res.verdict in {"approve", "revise", "reject"}
    assert not res.abstained
    assert res.reasoning


def test_pro_tier_model_choice():
    res = run_pipeline(MockProvider(), "Explain equal protection.", "US", "pro",
                       preference="premium-o")
    assert res.model_used in {"premium-o", "premium-a"}


def test_verifier_model_ignores_user_preference():
    """A user picking an answer model must never change which model verifies it -
    otherwise the verifier could end up checking the drafter's own output with the same
    model, defeating the independent-verification guarantee."""
    from app.services.model_router import pick_model
    assert pick_model("pro", "verify", preference="premium-a") == "premium-o"
    assert pick_model("pro", "verify", preference=None) == "premium-o"
    assert pick_model("pro", "answer", preference="premium-a") == "premium-a"
    # free/plus don't allow model choice at all, so preference must never leak through
    assert pick_model("free", "answer", preference="premium-a") == "oss-flash"
    assert pick_model("plus", "verify", preference="premium-a") == "premium-a"  # plus's own verifier


def test_offtopic_question_abstains():
    res = run_pipeline(MockProvider(), "recipe for chocolate cake", "US", "free")
    assert res.abstained and res.verdict == "abstain"
    assert not res.citations
    assert "couldn't find authoritative support" in res.answer.lower()


def test_streaming_repair_resets_between_attempts():
    """A rejected first attempt must not leak into what the user ultimately
    sees, and exactly one token_reset event should mark the boundary."""
    import json as _json
    from app.services.agents import pipeline_events
    from app.services.llm_providers import BaseProvider, LLMResult

    class RejectThenApprove(BaseProvider):
        def __init__(self):
            self.verify_calls = 0
            self.draft_calls = 0

        def complete(self, model_key, system, prompt, json_mode=False, temperature=0.2):
            if "RESEARCHER" in system:
                return LLMResult(_json.dumps({"issue": "x", "queries": ["equal protection"]}), 5, 5)
            self.verify_calls += 1
            verdict = "reject" if self.verify_calls == 1 else "approve"
            return LLMResult(_json.dumps({"verdict": verdict, "notes": "add a citation",
                                         "unsupported_claims": []}), 5, 5)

        def complete_stream(self, model_key, system, prompt, usage_out, json_mode=True,
                            temperature=0.2):
            self.draft_calls += 1
            usage_out["tokens_in"] = 10
            usage_out["tokens_out"] = 10
            if self.draft_calls == 1:
                text = _json.dumps({"reasoning": "weak", "answer": "This is a weak first answer.",
                                   "cited_ids": []})
            else:
                text = _json.dumps({"reasoning": "solid",
                                   "answer": "Equal protection applies here [usconst-amend-14-s1].",
                                   "cited_ids": ["usconst-amend-14-s1"]})
            for i in range(0, len(text), 3):
                yield text[i:i + 3]

    events = list(pipeline_events(RejectThenApprove(), "Explain equal protection.", "US", "free"))
    types = [e[0] for e in events]
    assert types.count("token_reset") == 1
    reset_at = types.index("token_reset")

    before = "".join(e[1]["text"] for e in events[:reset_at] if e[0] == "token")
    after = "".join(e[1]["text"] for e in events[reset_at + 1:] if e[0] == "token")
    assert "weak first answer" in before
    assert "weak first answer" not in after

    result = next(e[1] for e in events if e[0] == "result")
    assert "weak first answer" not in result.answer
    assert "Equal protection applies here" in result.answer
    assert result.verdict == "approve"
    assert result.citations[0]["id"] == "usconst-amend-14-s1"
