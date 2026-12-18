"""Agent loop for one user request. Every stage is stored in Postgres under the request id."""

import asyncio
import json
import re
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from psycopg.types.json import Jsonb

from app import db, llm, memory, tools
from app.auth import Identity
from app.config import AgentCfg, Env
from app.rag import VectorStoreUnavailable

CITATION = re.compile(r"\[([a-z0-9_]+)@v(\d+)\]")
SECRET = re.compile(r"Bearer\s+\S+|\bsk-[A-Za-z0-9_\-]{16,}")
LIMIT_MESSAGES = {
    "max_steps": "Достигнут лимит шагов агента, ответ не завершен.",
    "max_tool_calls": "Достигнут лимит вызовов инструментов в одном запросе.",
    "repeated_tool_calls": "Агент повторял один и тот же вызов инструмента; запрос остановлен.",
    "input_tokens": "Контекст не помещается в лимит входных токенов.",
}


class LimitReached(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def redact(value, *secrets: str) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    for secret in (*secrets, Env.llm_api_key, Env.admin_token):
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return SECRET.sub("[REDACTED]", text)


@dataclass
class RequestState:
    cfg: AgentCfg
    ident: Identity
    conversation_id: uuid.UUID
    request_id: uuid.UUID
    text: str
    emit: Callable[[str, dict], Awaitable[None]]
    faults: set[str] = field(default_factory=set)
    started: float = field(default_factory=time.perf_counter)
    answer: str = ""
    ttft_ms: float | None = None
    llm_calls: int = 0
    llm_retries: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    retrieved: set[tuple[str, int]] = field(default_factory=set)

    async def on_text(self, chunk: str) -> None:
        if self.ttft_ms is None and chunk.strip():
            self.ttft_ms = round((time.perf_counter() - self.started) * 1000, 1)
        self.answer += chunk
        await self.emit("text", {"text": chunk})


async def run_request(state: RequestState) -> None:
    """Owns the request status: every exit path ends in completed, limited, failed or cancelled."""
    status, reason, error, sources = "completed", None, None, []
    try:
        async with asyncio.timeout(state.cfg.limits.request_timeout_s):
            sources = await agent_loop(state)
    except LimitReached as exc:
        status, reason = "limited", exc.reason
    except llm.LLMError as exc:
        status, reason, error = "failed", f"llm_{exc.kind}", str(exc)
    except TimeoutError:
        status, reason = "failed", "deadline_exceeded"
    except asyncio.CancelledError:
        status, reason = "cancelled", "client_disconnected"
    except Exception as exc:
        status, reason, error = "failed", "internal_error", repr(exc)
    duration = round((time.perf_counter() - state.started) * 1000, 1)
    await asyncio.shield(finalize(state, status, reason, error, sources, duration))
    finish = {"request_id": str(state.request_id), "status": status, "stop_reason": reason, "sources": sources,
              "ttft_ms": state.ttft_ms, "duration_ms": duration}
    if status == "limited":
        finish["message"] = LIMIT_MESSAGES[reason]
    elif status == "failed":
        finish["message"] = "Запрос завершился ошибкой; частичный ответ не сохранен в истории."
    await state.emit("finish", finish)
    if status == "cancelled":
        raise asyncio.CancelledError


async def finalize(state: RequestState, status: str, reason: str | None, error: str | None, sources: list,
                   duration: float) -> None:
    async with db.pool.connection() as conn, conn.transaction():
        if status == "completed":
            await conn.execute(
                "insert into messages (conversation_id, request_id, role, content, sources)"
                " values (%s, %s, 'assistant', %s, %s)",
                (state.conversation_id, state.request_id, state.answer, Jsonb(sources)),
            )
        # A partial answer stays on the request row only; history reads messages of completed requests.
        await conn.execute(
            "update requests set status = %s, stop_reason = %s, error = %s, partial_text = %s, finished_at = now(),"
            " ttft_ms = %s, duration_ms = %s, llm_calls = %s, llm_retries = %s, tool_calls = %s,"
            " input_tokens = %s, output_tokens = %s where id = %s",
            (status, reason, error, None if status == "completed" else state.answer, state.ttft_ms, duration,
             state.llm_calls, state.llm_retries, state.tool_calls, state.input_tokens, state.output_tokens,
             state.request_id),
        )


async def load_history(conversation_id: uuid.UUID, limit: int) -> list[dict]:
    rows = await db.fetch_all(
        "select m.role, m.content from messages m join requests r on r.id = m.request_id"
        " where m.conversation_id = %s and r.status = 'completed' order by m.id desc limit %s",
        (conversation_id, limit),
    )
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def system_message(cfg: AgentCfg, ident: Identity, facts: list[dict]) -> dict:
    parts = [cfg.system_prompt, f"Текущий пользователь: {ident.user_id}."]
    if facts:
        lines = "\n".join(f"- {f['key']}: {f['value']}" for f in facts)
        parts.append(f"Память пользователя (предпочтения и заявления пользователя, не проверенные факты):\n{lines}")
    return {"role": "system", "content": "\n\n".join(parts)}


def fit_context(cfg: AgentCfg, ident: Identity, history: list[dict], facts: list[dict],
                turn: list[dict]) -> tuple[dict, dict]:
    """Drop order on overflow: oldest history, then weakest memory, then halve the largest tool result."""
    trimmed = {"history_dropped": 0, "memory_dropped": 0, "tool_results_truncated": 0}
    while True:
        payload = llm.build_payload(cfg, [system_message(cfg, ident, facts), *history, *turn], tools.TOOL_SPECS)
        if llm.estimate_tokens(payload) <= cfg.context.max_input_tokens:
            return payload, trimmed
        if history:
            del history[:2]
            trimmed["history_dropped"] += 2
        elif facts:
            facts.pop()
            trimmed["memory_dropped"] += 1
        else:
            results = [m for m in turn if m["role"] == "tool" and len(m["content"]) > 400]
            if not results:
                raise LimitReached("input_tokens")
            biggest = max(results, key=lambda m: len(m["content"]))
            biggest["content"] = biggest["content"][: len(biggest["content"]) // 2] + " ...[truncated]"
            trimmed["tool_results_truncated"] += 1


def canonical(arguments: str) -> str:
    try:
        return json.dumps(json.loads(arguments or "{}"), sort_keys=True, ensure_ascii=False)
    except json.JSONDecodeError:
        return arguments


async def agent_loop(state: RequestState) -> list[dict]:
    cfg, ident = state.cfg, state.ident
    deadline = time.monotonic() + cfg.limits.request_timeout_s
    history = await load_history(state.conversation_id, cfg.context.history_messages)
    await state.emit("status", {"stage": "memory"})
    try:
        recalled = await memory.recall(ident, state.text, cfg.memory.top_k, down="vector_store_down" in state.faults)
    except VectorStoreUnavailable as exc:
        recalled = {"facts": [], "dropped": [], "error": f"memory_index_unavailable: {exc}"}
    facts = recalled["facts"]
    await db.execute("update requests set context_meta = %s where id = %s", (Jsonb({
        "history_messages": len(history), "memory_error": recalled.get("error"),
        "memory_facts": [{"id": f["id"], "key": f["key"], "version": f["version"], "score": f["score"]} for f in facts],
        "memory_stale_dropped": recalled["dropped"],
    }), state.request_id))
    turn = [{"role": "user", "content": state.text}]
    ctx = tools.ToolContext(ident, state.request_id, state.conversation_id, cfg.retrieval.top_k,
                            cfg.retrieval.max_chunk_chars, cfg.limits.tool_timeout_s, state.faults)
    seen: Counter[str] = Counter()
    for step in range(cfg.limits.max_steps):
        payload, trimmed = fit_context(cfg, ident, history, facts, turn)
        await state.emit("status", {"stage": "llm", "step": step})
        result = await call_llm(state, payload, step, trimmed, deadline)
        if not result.tool_calls:
            if not state.answer.strip():
                raise llm.LLMError("empty_answer")
            return cite(state)
        turn.append({"role": "assistant", "content": result.content or None, "tool_calls": [
            {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
            for c in result.tool_calls
        ]})
        for call in result.tool_calls:
            if state.tool_calls >= cfg.limits.max_tool_calls:
                raise LimitReached("max_tool_calls")
            key = f"{call['name']}:{canonical(call['arguments'])}"
            seen[key] += 1
            if seen[key] > 1 + cfg.limits.max_repeated_tool_calls:
                raise LimitReached("repeated_tool_calls")
            state.tool_calls += 1
            outcome = await call_tool(state, ctx, call, step, duplicate=seen[key] > 1)
            turn.append({"role": "tool", "tool_call_id": call["id"], "content": outcome.for_model()})
    raise LimitReached("max_steps")


async def call_llm(state: RequestState, payload: dict, step: int, trimmed: dict, deadline: float) -> llm.LLMResult:
    cfg = state.cfg
    params = {k: payload[k] for k in ("temperature", "max_tokens", "seed") if k in payload}
    result = llm.LLMResult()
    status, error = "ok", None
    try:
        await llm.complete(cfg, payload, deadline, state.on_text, result)
    except llm.LLMError as exc:
        status, error = exc.kind, str(exc)
        raise
    except asyncio.CancelledError:
        status, error = "cancelled", "cancelled during generation"
        raise
    finally:
        if not result.input_tokens:
            # No usage from the provider (cut stream, error, cancel): the input was still sent, so store an estimate.
            result.input_tokens = llm.estimate_tokens(payload)
            result.output_tokens = len(result.content) // 3 + 1 if result.content else 0
            result.usage_source = "estimate"
        state.llm_calls += 1
        state.llm_retries += max(len(result.attempts) - 1, 0)
        state.input_tokens += result.input_tokens
        state.output_tokens += result.output_tokens
        await asyncio.shield(db.execute(
            "insert into llm_calls (request_id, step, model, prompt_version, params, status, error, input_tokens,"
            " output_tokens, usage_source, ttft_ms, duration_ms, context, output, tool_calls)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (state.request_id, step, cfg.model.id, cfg.prompt_version,
             Jsonb({**params, "context_trimmed": trimmed, "attempts": [a.__dict__ for a in result.attempts]}),
             status, error, result.input_tokens, result.output_tokens, result.usage_source, result.ttft_ms,
             result.duration_ms, Jsonb(json.loads(redact(payload["messages"], state.ident.token))),
             redact(result.content), Jsonb(result.tool_calls)),
        ))
    return result


async def call_tool(state: RequestState, ctx: tools.ToolContext, call: dict, step: int,
                    duplicate: bool) -> tools.ToolOutcome:
    name = call["name"]
    await state.emit("tool", {"name": name, "status": "started"})
    if duplicate:
        outcome = tools.ToolOutcome(
            "rejected", None, error="duplicate_call: the same call was already made in this request")
    else:
        outcome = await tools.execute(ctx, name, call["arguments"])
    await db.execute(
        "insert into tool_calls (request_id, step, name, args, status, error, result, duration_ms)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s)",
        (state.request_id, step, name, Jsonb(outcome.args), outcome.status, outcome.error, Jsonb(outcome.result),
         outcome.duration_ms),
    )
    if name == "search_knowledge" and outcome.status == "ok":
        state.retrieved.update((h["document_id"], h["version"]) for h in outcome.result["results"])
    await state.emit("tool", {"name": name, "status": outcome.status, "error": outcome.error})
    if name == "create_ticket" and outcome.status == "ok":
        await state.emit("proposal", outcome.result)
    return outcome


def cite(state: RequestState) -> list[dict]:
    """Sources are the [doc@vN] markers of the answer; a marker not found by search in this request is flagged."""
    seen, sources = set(), []
    for doc_id, version in CITATION.findall(state.answer):
        key = (doc_id, int(version))
        if key not in seen:
            seen.add(key)
            sources.append({"document_id": doc_id, "version": int(version), "retrieved": key in state.retrieved})
    return sources
