"""LLM provider abstraction: MockProvider (offline) and LiveProvider (real REST)."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Iterator

from ..config import MODEL_REGISTRY, settings
from ..logging_config import get_logger

log = get_logger("lexa.llm")


@dataclass
class LLMResult:
    text: str
    tokens_in: int
    tokens_out: int


def extract_json(text: str) -> dict:
    if not text:
        return {}
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else None
    if candidate is None:
        start, depth = None, 0
        for i, c in enumerate(text):
            if c == "{":
                if start is None:
                    start = i
                depth += 1
            elif c == "}" and start is not None:
                depth -= 1
                if depth == 0:
                    candidate = text[start:i + 1]
                    break
    if candidate is None:
        return {}
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        return {}


def _unescape_json_prefix(raw: str) -> tuple[str, bool]:
    """Best-effort incremental unescape of a JSON string body (the text after
    the opening quote, possibly incomplete). Returns (text_so_far, closed) -
    closed is True only once an unescaped closing quote is found. Never
    consumes a trailing incomplete escape sequence (e.g. a \\uXXXX split
    across a chunk boundary), so feeding more data later continues correctly
    instead of corrupting output."""
    out = []
    i, n = 0, len(raw)
    while i < n:
        c = raw[i]
        if c == '"':
            return "".join(out), True
        if c == "\\":
            if i + 1 >= n:
                break
            nc = raw[i + 1]
            if nc == "u":
                if i + 6 > n:
                    break
                try:
                    out.append(chr(int(raw[i + 2:i + 6], 16)))
                except ValueError:
                    out.append("?")
                i += 6
                continue
            out.append({"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f",
                       '"': '"', "\\": "\\", "/": "/"}.get(nc, nc))
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out), False


class JSONStringFieldStream:
    """Incrementally extracts one string field's value from raw text chunks
    that together form a JSON object being generated live, without needing
    the object to be valid/complete JSON yet. Feed it raw deltas as they
    arrive; each call returns only the newly-revealed, already-unescaped
    characters of the target field (empty string if nothing new is visible
    yet, e.g. while still inside an earlier field). Exhaustively tested
    against every possible chunk-split point - see tests/test_providers.py.
    """

    def __init__(self, field_name: str):
        self._key_re = re.compile(rf'"{re.escape(field_name)}"\s*:\s*"')
        self._raw = ""
        self._value_start: int | None = None
        self.revealed_length = 0
        self.done = False

    def feed(self, chunk: str) -> str:
        if self.done or not chunk:
            return ""
        self._raw += chunk
        if self._value_start is None:
            m = self._key_re.search(self._raw)
            if not m:
                return ""
            self._value_start = m.end()
        text, closed = _unescape_json_prefix(self._raw[self._value_start:])
        if closed:
            self.done = True
        new_text = text[self.revealed_length:]
        self.revealed_length = len(text)
        return new_text


def _iter_sse(response) -> Iterator[tuple[str | None, dict]]:
    """Parses a Server-Sent Events HTTP response into (event_name, data) pairs,
    one per 'data:' payload, skipping any '[DONE]' sentinel and any frame
    whose data isn't valid JSON (SSE keep-alive comments, etc.)."""
    event_name = None
    data_lines: list[str] = []

    def _flush():
        nonlocal event_name, data_lines
        if data_lines:
            data_str = "\n".join(data_lines)
            if data_str.strip() and data_str.strip() != "[DONE]":
                try:
                    yield event_name, json.loads(data_str)
                except json.JSONDecodeError:
                    pass
        event_name, data_lines = None, []

    for raw_line in response.iter_lines():
        line = raw_line if isinstance(raw_line, str) else raw_line.decode("utf-8", "ignore")
        if line == "":
            yield from _flush()
            continue
        if line.startswith("event:"):
            event_name = line[len("event:"):].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:"):].strip())
    yield from _flush()


class BaseProvider:
    def complete(self, model_key: str, system: str, prompt: str,
                 json_mode: bool = False, temperature: float = 0.2) -> LLMResult:
        raise NotImplementedError

    def complete_stream(self, model_key: str, system: str, prompt: str, usage_out: dict,
                        json_mode: bool = True, temperature: float = 0.2) -> Iterator[str]:
        """Yields raw text deltas as they arrive (NOT yet extracted/filtered -
        for JSON-mode calls this is the raw, in-progress JSON text). On
        completion, usage_out (caller-owned, not shared provider state - safe
        under concurrent requests) is populated with tokens_in/tokens_out.
        No retry-on-failure here, unlike complete(): once tokens have started
        reaching the user, retrying from scratch isn't meaningful - callers
        should let a stream failure propagate to their existing error path.
        """
        raise NotImplementedError


class MockProvider(BaseProvider):
    def complete(self, model_key, system, prompt, json_mode=False, temperature=0.2) -> LLMResult:
        tin = max(1, len((system + prompt).split()))
        fact_ids = re.findall(r"\[([\w\-]+#?\w*)\]", prompt)
        if "VERIFIER" in system:
            has_cite = "[" in prompt and ("amend" in prompt.lower() or "#chunk" in prompt or
                                          any(c.startswith("usconst") for c in fact_ids))
            out = json.dumps({
                "verdict": "approve" if has_cite else "reject",
                "notes": "" if has_cite else "Claims lack citations to retrieved facts.",
                "unsupported_claims": [],
            })
        elif "DRAFTER" in system:
            ids = fact_ids[:2] or ["F1"]
            cites = "".join(f" [{i}]" for i in ids)
            out = json.dumps({
                "reasoning": "Identified the controlling passages and mapped each claim to a retrieved fact.",
                "answer": (f"Based on the retrieved authority, the governing rule is summarized here{cites}. "
                           "Application depends on your specific facts and jurisdiction."),
                "cited_ids": ids,
            })
        elif "RESEARCHER" in system:
            out = json.dumps({
                "issue": "Identify the controlling legal rule for the question.",
                "queries": [prompt[:80], "relevant statutory and constitutional authority"],
            })
        else:
            out = "[mock model output]"
        return LLMResult(text=out, tokens_out=max(1, len(out.split())), tokens_in=tin)

    def complete_stream(self, model_key, system, prompt, usage_out, json_mode=True,
                        temperature=0.2) -> Iterator[str]:
        # Nothing is actually being generated live, so simulate a natural
        # typing cadence over the already-known text - same shape of output
        # (raw delta chunks) as the live path, so callers don't special-case it.
        result = self.complete(model_key, system, prompt, json_mode=json_mode,
                               temperature=temperature)
        usage_out["tokens_in"] = result.tokens_in
        usage_out["tokens_out"] = result.tokens_out
        step = 6
        for i in range(0, len(result.text), step):
            yield result.text[i:i + step]


def _is_retryable(exc: Exception) -> bool:
    """Network/timeout errors and 429/5xx are worth retrying - a bad API key (401), a
    malformed request (400), or an unknown model (404) will fail identically every time,
    so retrying those just delays surfacing the real error to the user."""
    import httpx
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return code == 429 or code >= 500
    return isinstance(exc, (httpx.TransportError, httpx.TimeoutException))


class LiveProvider(BaseProvider):
    def __init__(self):
        import httpx
        self._client = httpx.Client(timeout=settings.request_timeout_seconds)

    def complete(self, model_key, system, prompt, json_mode=False, temperature=0.2) -> LLMResult:
        spec = MODEL_REGISTRY[model_key]
        for attempt in range(settings.max_provider_retries + 1):
            try:
                if spec.provider == "anthropic":
                    return self._anthropic(spec.model_id, system, prompt, temperature)
                if spec.provider == "openai":
                    return self._openai(spec.model_id, system, prompt, json_mode, temperature)
                if spec.provider == "google":
                    return self._google(spec.model_id, system, prompt, temperature)
                raise ValueError(f"Unknown provider: {spec.provider}")
            except Exception as e:  # noqa: BLE001
                log.warning("provider call failed", extra={"extra_fields": {
                    "provider": spec.provider, "attempt": attempt, "error": str(e)}})
                if not _is_retryable(e) or attempt == settings.max_provider_retries:
                    raise RuntimeError(f"Provider {spec.provider} failed: {e}") from e
                time.sleep(0.5 * (attempt + 1))

    def complete_stream(self, model_key, system, prompt, usage_out, json_mode=True,
                        temperature=0.2) -> Iterator[str]:
        spec = MODEL_REGISTRY[model_key]
        usage_out.setdefault("tokens_in", 0)
        usage_out.setdefault("tokens_out", 0)
        if spec.provider == "anthropic":
            yield from self._anthropic_stream(spec.model_id, system, prompt, temperature, usage_out)
        elif spec.provider == "openai":
            yield from self._openai_stream(spec.model_id, system, prompt, json_mode, temperature, usage_out)
        elif spec.provider == "google":
            yield from self._google_stream(spec.model_id, system, prompt, temperature, usage_out)
        else:
            raise ValueError(f"Unknown provider: {spec.provider}")

    def _anthropic(self, model_id, system, prompt, temperature) -> LLMResult:
        r = self._client.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": settings.anthropic_api_key,
                     "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": model_id, "max_tokens": 2048, "temperature": temperature,
                  "system": system, "messages": [{"role": "user", "content": prompt}]},
        )
        r.raise_for_status()
        data = r.json()
        text = "".join(b.get("text", "") for b in data.get("content", []))
        u = data.get("usage", {})
        return LLMResult(text, u.get("input_tokens", 0), u.get("output_tokens", 0))

    def _anthropic_stream(self, model_id, system, prompt, temperature, usage_out) -> Iterator[str]:
        with self._client.stream(
            "POST", "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": settings.anthropic_api_key,
                     "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": model_id, "max_tokens": 2048, "temperature": temperature,
                  "system": system, "messages": [{"role": "user", "content": prompt}],
                  "stream": True},
        ) as response:
            response.raise_for_status()
            for event_name, data in _iter_sse(response):
                if event_name == "content_block_delta":
                    delta = data.get("delta", {})
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        yield delta["text"]
                elif event_name == "message_start":
                    usage_out["tokens_in"] = (data.get("message", {}).get("usage", {})
                                              .get("input_tokens", 0))
                elif event_name == "message_delta":
                    usage_out["tokens_out"] = data.get("usage", {}).get("output_tokens", 0)

    def _openai(self, model_id, system, prompt, json_mode, temperature) -> LLMResult:
        body = {"model": model_id, "temperature": temperature,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": prompt}]}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        r = self._client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {settings.openai_api_key}"}, json=body)
        r.raise_for_status()
        data = r.json()
        text = data["choices"][0]["message"]["content"]
        u = data.get("usage", {})
        return LLMResult(text, u.get("prompt_tokens", 0), u.get("completion_tokens", 0))

    def _openai_stream(self, model_id, system, prompt, json_mode, temperature, usage_out) -> Iterator[str]:
        body = {"model": model_id, "temperature": temperature, "stream": True,
                "stream_options": {"include_usage": True},
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": prompt}]}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        with self._client.stream(
            "POST", "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {settings.openai_api_key}"}, json=body,
        ) as response:
            response.raise_for_status()
            for _, data in _iter_sse(response):
                for choice in data.get("choices") or []:
                    text = (choice.get("delta") or {}).get("content")
                    if text:
                        yield text
                usage = data.get("usage")
                if usage:
                    usage_out["tokens_in"] = usage.get("prompt_tokens", 0)
                    usage_out["tokens_out"] = usage.get("completion_tokens", 0)

    def _google(self, model_id, system, prompt, temperature) -> LLMResult:
        r = self._client.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
            f"?key={settings.google_api_key}",
            json={"system_instruction": {"parts": [{"text": system}]},
                  "contents": [{"parts": [{"text": prompt}]}],
                  "generationConfig": {"temperature": temperature}})
        r.raise_for_status()
        data = r.json()
        cand = data["candidates"][0]["content"]["parts"][0]["text"]
        u = data.get("usageMetadata", {})
        return LLMResult(cand, u.get("promptTokenCount", 0), u.get("candidatesTokenCount", 0))

    def _google_stream(self, model_id, system, prompt, temperature, usage_out) -> Iterator[str]:
        with self._client.stream(
            "POST",
            f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:streamGenerateContent"
            f"?alt=sse&key={settings.google_api_key}",
            json={"system_instruction": {"parts": [{"text": system}]},
                  "contents": [{"parts": [{"text": prompt}]}],
                  "generationConfig": {"temperature": temperature}},
        ) as response:
            response.raise_for_status()
            for _, data in _iter_sse(response):
                for cand in data.get("candidates") or []:
                    for part in cand.get("content", {}).get("parts", []):
                        if part.get("text"):
                            yield part["text"]
                usage = data.get("usageMetadata")
                if usage:
                    usage_out["tokens_in"] = usage.get("promptTokenCount", 0)
                    usage_out["tokens_out"] = usage.get("candidatesTokenCount", 0)


_provider: BaseProvider | None = None


def get_provider() -> BaseProvider:
    global _provider
    if _provider is None:
        _provider = LiveProvider() if settings.llm_provider == "live" else MockProvider()
    return _provider
