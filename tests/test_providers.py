"""Provider tests: tolerant JSON extraction and the mock pipeline contract."""
from __future__ import annotations

import json

from app.services.llm_providers import MockProvider, extract_json


def test_extract_json_fenced():
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_extract_json_inline_prose():
    assert extract_json('Sure! {"verdict":"approve","notes":""} done')["verdict"] == "approve"


def test_extract_json_garbage():
    assert extract_json("no json here") == {}


def test_mock_drafter_returns_citations():
    m = MockProvider()
    out = m.complete("oss-flash", "DRAFTER ...", "GROUNDED FACTS:\n[usconst-amend-1] text", json_mode=True)
    data = extract_json(out.text)
    assert "answer" in data and data["cited_ids"]


import httpx
import pytest

from app.services.llm_providers import LiveProvider


def _provider_with(handler):
    p = LiveProvider.__new__(LiveProvider)
    p._client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    return p


def test_live_anthropic_request_and_parse():
    def handler(req):
        assert req.url.path == "/v1/messages"
        assert "x-api-key" in req.headers and "anthropic-version" in req.headers
        return httpx.Response(200, json={"content": [{"type": "text", "text": "hello"}],
                                         "usage": {"input_tokens": 3, "output_tokens": 2}})
    r = _provider_with(handler).complete("premium-a", "sys", "prompt")
    assert r.text == "hello" and r.tokens_in == 3 and r.tokens_out == 2


def test_live_openai_request_and_parse():
    def handler(req):
        assert req.url.path == "/v1/chat/completions"
        assert req.headers["authorization"].startswith("Bearer")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                         "usage": {"prompt_tokens": 5, "completion_tokens": 4}})
    r = _provider_with(handler).complete("mid", "sys", "prompt", json_mode=True)
    assert r.text == "ok" and r.tokens_in == 5 and r.tokens_out == 4


def test_live_google_request_and_parse():
    def handler(req):
        assert "generateContent" in req.url.path
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "yo"}]}}],
                                         "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 1}})
    r = _provider_with(handler).complete("oss-flash", "sys", "prompt")
    assert r.text == "yo" and r.tokens_in == 7 and r.tokens_out == 1


def test_live_retries_then_raises(monkeypatch):
    import app.services.llm_providers as m
    monkeypatch.setattr(m.time, "sleep", lambda *_: None)
    calls = {"n": 0}
    def handler(req):
        calls["n"] += 1
        return httpx.Response(500, json={"error": "boom"})
    with pytest.raises(RuntimeError):
        _provider_with(handler).complete("mid", "s", "p")
    assert calls["n"] >= 2


def test_live_does_not_retry_non_transient_client_error(monkeypatch):
    """A 401 (bad key) or 400 (bad request) will fail identically every time - retrying
    just delays surfacing the real error. Only 429/5xx/network errors are worth retrying."""
    import app.services.llm_providers as m
    monkeypatch.setattr(m.time, "sleep", lambda *_: None)
    calls = {"n": 0}
    def handler(req):
        calls["n"] += 1
        return httpx.Response(401, json={"error": "bad api key"})
    with pytest.raises(RuntimeError):
        _provider_with(handler).complete("mid", "s", "p")
    assert calls["n"] == 1


def test_live_retries_429_and_5xx_but_not_404():
    from app.services.llm_providers import _is_retryable
    def status_exc(code):
        req = httpx.Request("POST", "https://example.com")
        resp = httpx.Response(code, request=req)
        return httpx.HTTPStatusError("x", request=req, response=resp)
    assert _is_retryable(status_exc(429))
    assert _is_retryable(status_exc(500))
    assert _is_retryable(status_exc(503))
    assert not _is_retryable(status_exc(400))
    assert not _is_retryable(status_exc(401))
    assert not _is_retryable(status_exc(404))


def test_embedder_factory_defaults_to_hashing():
    from app.rag.embeddings import get_embedder, HashingEmbedder
    assert isinstance(get_embedder(), HashingEmbedder)


def _stream_provider_with(sse_bytes):
    def handler(req):
        return httpx.Response(200, content=sse_bytes,
                              headers={"content-type": "text/event-stream"})
    p = LiveProvider.__new__(LiveProvider)
    p._client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    return p


def test_json_field_stream_exhaustive_chunk_boundaries():
    from app.services.llm_providers import JSONStringFieldStream
    obj = {"reasoning": "r", "answer": "Grounded rule [usconst-amend-1] applies here, per "
                                       "[usconst-amend-14-s1].",
          "cited_ids": ["usconst-amend-1", "usconst-amend-14-s1"]}
    raw = json.dumps(obj)
    for split_at in range(1, len(raw)):
        s = JSONStringFieldStream("answer")
        got = s.feed(raw[:split_at]) + s.feed(raw[split_at:])
        assert got == obj["answer"], f"mismatch splitting at {split_at}: {got!r}"


def test_json_field_stream_handles_escapes_and_decoy_keys():
    from app.services.llm_providers import JSONStringFieldStream
    obj = {"reasoning": 'mentions the word "answer" here as a decoy, not the real field',
          "answer": "Real content with \\backslash\\, \"quotes\", and unicode \u2014 dash.",
          "cited_ids": []}
    raw = json.dumps(obj)
    for chunk_size in (1, 2, 3, 7, len(raw)):
        s = JSONStringFieldStream("answer")
        got = "".join(s.feed(raw[i:i + chunk_size]) for i in range(0, len(raw), chunk_size))
        assert got == obj["answer"]
        assert s.done


def test_live_anthropic_streaming_reconstructs_answer_and_usage():
    sse = (b'event: message_start\n'
          b'data: {"type":"message_start","message":{"usage":{"input_tokens":25}}}\n\n'
          b'event: content_block_delta\n'
          b'data: {"delta":{"type":"text_delta","text":"{\\"reasoning\\": \\"x\\", '
          b'\\"answer\\": \\"The rule is"}}\n\n'
          b'event: content_block_delta\n'
          b'data: {"delta":{"type":"text_delta","text":" [id1].\\", \\"cited_ids\\": [\\"id1\\"]}"}}\n\n'
          b'event: message_delta\n'
          b'data: {"delta":{},"usage":{"output_tokens":42}}\n\n')
    p = _stream_provider_with(sse)
    usage: dict = {}
    chunks = list(p.complete_stream("premium-a", "DRAFTER", "prompt", usage))
    full = "".join(chunks)
    parsed = extract_json(full)
    assert parsed["answer"] == "The rule is [id1]."
    assert parsed["cited_ids"] == ["id1"]
    assert usage == {"tokens_in": 25, "tokens_out": 42}


def test_live_openai_streaming_reconstructs_answer_and_usage():
    sse = (b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
          b'data: {"choices":[{"delta":{"content":"{\\"reasoning\\": \\"x\\", '
          b'\\"answer\\": \\"The rule is [id1].\\", "}}]}\n\n'
          b'data: {"choices":[{"delta":{"content":"\\"cited_ids\\": [\\"id1\\"]}"}}]}\n\n'
          b'data: {"choices":[],"usage":{"prompt_tokens":30,"completion_tokens":40}}\n\n'
          b'data: [DONE]\n\n')
    p = _stream_provider_with(sse)
    usage: dict = {}
    chunks = list(p.complete_stream("mid", "DRAFTER", "prompt", usage))
    parsed = extract_json("".join(chunks))
    assert parsed["answer"] == "The rule is [id1]."
    assert usage == {"tokens_in": 30, "tokens_out": 40}


def test_live_google_streaming_reconstructs_answer_and_usage():
    sse = (b'data: {"candidates":[{"content":{"parts":[{"text":"{\\"reasoning\\": \\"x\\", '
          b'\\"answer\\": \\"The rule is [id1].\\", "}]}}]}\n\n'
          b'data: {"candidates":[{"content":{"parts":[{"text":"\\"cited_ids\\": [\\"id1\\"]}"}]}}],'
          b'"usageMetadata":{"promptTokenCount":28,"candidatesTokenCount":38}}\n\n')
    p = _stream_provider_with(sse)
    usage: dict = {}
    chunks = list(p.complete_stream("oss-flash", "DRAFTER", "prompt", usage))
    parsed = extract_json("".join(chunks))
    assert parsed["answer"] == "The rule is [id1]."
    assert usage == {"tokens_in": 28, "tokens_out": 38}


def test_mock_provider_stream_matches_non_streaming_answer():
    from app.services.llm_providers import JSONStringFieldStream
    mp = MockProvider()
    usage: dict = {}
    field_stream = JSONStringFieldStream("answer")
    chunks = []
    for delta in mp.complete_stream("oss-flash", "DRAFTER", "GROUNDED FACTS:\n[usconst-amend-1] x", usage):
        chunks.append(delta)
        field_stream.feed(delta)
    full = "".join(chunks)
    non_streamed = mp.complete("oss-flash", "DRAFTER", "GROUNDED FACTS:\n[usconst-amend-1] x")
    assert extract_json(full)["answer"] == extract_json(non_streamed.text)["answer"]
    assert len(chunks) > 1, "mock stream should yield multiple incremental chunks, not one blob"
    assert usage["tokens_in"] == non_streamed.tokens_in
