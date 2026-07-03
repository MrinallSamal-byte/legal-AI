"""Quota-gated legal Q&A: JSON /chat/ask and NDJSON streaming /chat/ask/stream."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..config import TIERS, settings
from ..db import Conversation, Message, User, get_db
from ..logging_config import get_logger
from ..safety import refusal_message, requires_licensed_professional
from ..services.agents import PipelineResult, pipeline_events, run_pipeline
from ..services.llm_providers import get_provider
from ..services.usage import check_quota, check_quota_locked, log_action

router = APIRouter(prefix="/chat", tags=["chat"])
log = get_logger("lexa.chat")


class AskIn(BaseModel):
    model_config = {"protected_namespaces": ()}
    question: str
    model_preference: str | None = None
    conversation_id: int | None = None
    jurisdiction: str | None = None  # overrides the account's default jurisdiction for this question


class RenameIn(BaseModel):
    title: str


class AskOut(BaseModel):
    model_config = {"protected_namespaces": ()}
    answer: str
    citations: list[dict]
    verdict: str
    model_used: str
    reasoning: str
    conversation_id: int
    quota_used: int
    quota_limit: int


def _precheck(body: AskIn, user: User, db: Session) -> str:
    if not body.question.strip():
        raise HTTPException(422, "Question must not be empty")
    if settings.require_email_verification and not user.email_verified:
        raise HTTPException(403, "Please verify your email before asking questions. "
                            "Check your inbox, or request a new link from account settings.")
    if requires_licensed_professional(body.question):
        raise HTTPException(403, refusal_message())
    # Locks the user's subscription row until _persist_and_log's final commit,
    # so a concurrent request from the same user can't pass this same check
    # before this request has logged its usage (see check_quota_locked).
    check = check_quota_locked(db, user.id)
    if not check.allowed:
        db.rollback()
        if check.reason == "cost_cap":
            raise HTTPException(402, f"Daily spend limit reached (${check.spent_usd:.2f} of "
                                f"${check.cost_cap_usd:.2f}). Resets within {TIERS[check.tier_name].window_hours}h.")
        raise HTTPException(402, f"Free-tier limit reached ({check.used}/{check.quota}). Upgrade for more uses.")
    return check.tier_name


def _persist_and_log(db: Session, user: User, body: AskIn, result: PipelineResult) -> int:
    convo = (db.get(Conversation, body.conversation_id) if body.conversation_id else None)
    if convo is None or convo.user_id != user.id:
        convo = Conversation(user_id=user.id, title=body.question[:60])
        db.add(convo)
        db.flush()
    db.add(Message(conversation_id=convo.id, role="user", content=body.question))
    db.add(Message(conversation_id=convo.id, role="assistant", content=result.answer,
                   citations_json=json.dumps(result.citations), verdict=result.verdict))
    # Single commit: this is what releases the row lock taken in _precheck, so
    # the lock covers the whole check -> pipeline -> log sequence atomically.
    log_action(db, user.id, result.model_used, result.tokens_in, result.tokens_out,
               result.cost_estimate, verdict=result.verdict, commit=False)
    db.commit()
    log.info("answered", extra={"extra_fields": {
        "user": user.id, "verdict": result.verdict, "model": result.model_used,
        "cost": result.cost_estimate}})
    return convo.id


@router.post("/ask", response_model=AskOut)
def ask(body: AskIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    tier = _precheck(body, user, db)
    result = run_pipeline(provider=get_provider(), question=body.question,
                          jurisdiction=body.jurisdiction or user.jurisdiction, tier_name=tier,
                          preference=body.model_preference)
    convo_id = _persist_and_log(db, user, body, result)
    _, used_after, limit = check_quota(db, user.id)
    return AskOut(answer=result.answer, citations=result.citations, verdict=result.verdict,
                  model_used=result.model_used, reasoning=result.reasoning,
                  conversation_id=convo_id, quota_used=used_after, quota_limit=limit)


@router.post("/ask/stream")
def ask_stream(body: AskIn, user: User = Depends(get_current_user),
               db: Session = Depends(get_db)):
    tier = _precheck(body, user, db)

    def generate():
        try:
            result: PipelineResult | None = None
            for kind, payload in pipeline_events(
                    provider=get_provider(), question=body.question,
                    jurisdiction=body.jurisdiction or user.jurisdiction, tier_name=tier,
                    preference=body.model_preference):
                if kind == "result":
                    result = payload
                    continue
                yield json.dumps({"type": kind, **payload}) + "\n"

            convo_id = _persist_and_log(db, user, body, result)
            _, used_after, limit = check_quota(db, user.id)
            yield json.dumps({
                "type": "done", "citations": result.citations, "verdict": result.verdict,
                "model_used": result.model_used, "reasoning": result.reasoning,
                "conversation_id": convo_id, "quota_used": used_after, "quota_limit": limit,
            }) + "\n"
        except Exception as exc:  # noqa: BLE001 - surface mid-stream failures to the client
            log.error("stream failed", extra={"extra_fields": {"user": user.id}}, exc_info=exc)
            yield json.dumps({"type": "error",
                              "detail": "Something went wrong while answering. Please retry."}) + "\n"

    return StreamingResponse(generate(), media_type="application/x-ndjson")


@router.get("/conversations")
def conversations(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(Conversation).filter_by(user_id=user.id).order_by(Conversation.id.desc()).all()
    return [{"id": c.id, "title": c.title, "created_at": c.created_at.isoformat()} for c in rows]


@router.get("/conversations/{cid}")
def conversation_detail(cid: int, user: User = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    convo = db.get(Conversation, cid)
    if convo is None or convo.user_id != user.id:
        raise HTTPException(404, "Conversation not found")
    msgs = (db.query(Message).filter_by(conversation_id=cid).order_by(Message.id).all())
    return {"id": convo.id, "title": convo.title,
            "messages": [{"role": m.role, "content": m.content, "verdict": m.verdict,
                          "citations": json.loads(m.citations_json or "[]")} for m in msgs]}


@router.patch("/conversations/{cid}")
def rename_conversation(cid: int, body: RenameIn, user: User = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    convo = db.get(Conversation, cid)
    if convo is None or convo.user_id != user.id:
        raise HTTPException(404, "Conversation not found")
    title = body.title.strip()
    if not title:
        raise HTTPException(422, "Title must not be empty")
    convo.title = title[:200]
    db.commit()
    return {"id": convo.id, "title": convo.title}


@router.delete("/conversations/{cid}", status_code=204)
def delete_conversation(cid: int, user: User = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    convo = db.get(Conversation, cid)
    if convo is None or convo.user_id != user.id:
        raise HTTPException(404, "Conversation not found")
    db.query(Message).filter_by(conversation_id=cid).delete(synchronize_session=False)
    db.delete(convo)
    db.commit()
