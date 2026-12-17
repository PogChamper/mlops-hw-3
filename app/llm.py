import asyncio
import json
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import httpx

from app.config import AgentCfg, Env

client = httpx.AsyncClient(base_url=Env.llm_base_url, trust_env=False)
RETRYABLE = {"rate_limited", "server_error", "connection"}


class LLMError(Exception):
    def __init__(self, kind: str, detail: str = "", retry_after: str | None = None):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.retry_after = retry_after


@dataclass
class Attempt:
    attempt: int
    status: str = "ok"
    error: str | None = None
    ttft_ms: float | None = None
    duration_ms: float = 0.0


@dataclass
class LLMResult:
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    usage_source: str = "provider"
    ttft_ms: float | None = None
    duration_ms: float = 0.0
    attempts: list[Attempt] = field(default_factory=list)


def estimate_tokens(payload: dict) -> int:
    # Conservative (about 3 chars per token for Cyrillic JSON); used for the context limit and when usage is missing.
    return len(json.dumps(payload, ensure_ascii=False)) // 3 + 1


def build_payload(cfg: AgentCfg, messages: list[dict], tools: list[dict]) -> dict:
    payload = {
        "model": cfg.model.id,
        "messages": messages,
        "tools": tools,
        "stream": True,
        "stream_options": {"include_usage": True},
        "temperature": cfg.model.temperature,
        "max_tokens": cfg.model.max_output_tokens,
    }
    if cfg.model.seed is not None:
        payload["seed"] = cfg.model.seed
    return payload


def retry_delay(attempt: int, retry_after: str | None) -> float:
    try:
        return float(retry_after)
    except (TypeError, ValueError):
        return 0.5 * 2**attempt + random.uniform(0, 0.25)


async def complete(cfg: AgentCfg, payload: dict, deadline: float, on_text: Callable[[str], Awaitable[None]],
                   result: LLMResult) -> None:
    """Stream one completion. Retries only while nothing was shown to the user, and never past the request deadline."""
    if not Env.llm_api_key:
        raise LLMError("not_configured", "LLM_API_KEY is not set")
    started = time.perf_counter()
    for n in range(cfg.limits.llm_max_retries + 1):
        if time.monotonic() >= deadline:
            raise LLMError("deadline_exceeded")
        attempt = Attempt(n)
        result.attempts.append(attempt)
        t0 = time.perf_counter()
        try:
            async with asyncio.timeout(min(cfg.limits.llm_attempt_timeout_s, deadline - time.monotonic())):
                await stream_once(payload, result, attempt, t0, on_text)
            result.duration_ms = ms(started)
            return
        except LLMError as exc:
            attempt.status, attempt.error = exc.kind, str(exc)
            if exc.kind not in RETRYABLE or n == cfg.limits.llm_max_retries:
                raise
            delay = retry_delay(n, exc.retry_after)
            if time.monotonic() + delay >= deadline:
                raise LLMError(exc.kind, "retry would pass the request deadline") from exc
            await asyncio.sleep(delay)
        except TimeoutError:
            attempt.status, attempt.error = "timeout", "attempt timeout"
            if result.content:
                raise LLMError("partial_stream", "timeout after partial output") from None
            if n == cfg.limits.llm_max_retries:
                raise LLMError("timeout") from None
        finally:
            attempt.duration_ms = ms(t0)
    raise LLMError("retries_exhausted")


async def stream_once(payload: dict, result: LLMResult, attempt: Attempt, t0: float,
                      on_text: Callable[[str], Awaitable[None]]) -> None:
    calls: dict[int, dict] = {}
    try:
        async with client.stream("POST", "/chat/completions", json=payload, timeout=httpx.Timeout(10, read=30),
                                 headers={"Authorization": f"Bearer {Env.llm_api_key}"}) as resp:
            if resp.status_code == 429:
                raise LLMError("rate_limited", "HTTP 429", resp.headers.get("retry-after"))
            if resp.status_code >= 500:
                raise LLMError("server_error", f"HTTP {resp.status_code}")
            if resp.status_code != 200:
                body = (await resp.aread()).decode(errors="replace")[:300]
                raise LLMError("bad_request", f"HTTP {resp.status_code} {body}")
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                chunk = json.loads(data)
                if chunk.get("usage"):
                    result.input_tokens = chunk["usage"].get("prompt_tokens", 0)
                    result.output_tokens = chunk["usage"].get("completion_tokens", 0)
                for choice in chunk.get("choices", []):
                    delta = choice.get("delta") or {}
                    if (delta.get("content") or delta.get("tool_calls")) and attempt.ttft_ms is None:
                        attempt.ttft_ms = result.ttft_ms = ms(t0)
                    if delta.get("content"):
                        result.content += delta["content"]
                        await on_text(delta["content"])
                    for tc in delta.get("tool_calls") or []:
                        slot = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                        slot["id"] = tc.get("id") or slot["id"]
                        fn = tc.get("function") or {}
                        slot["name"] += fn.get("name") or ""
                        slot["arguments"] += fn.get("arguments") or ""
    except httpx.TransportError as exc:
        if result.content:
            raise LLMError("partial_stream", type(exc).__name__) from exc
        raise LLMError("connection", type(exc).__name__) from exc
    result.tool_calls = [calls[i] for i in sorted(calls)]


def ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 1)
