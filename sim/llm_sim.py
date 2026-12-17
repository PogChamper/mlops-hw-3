"""OpenAI-compatible LLM simulator for free tests. Directives like [sim:429-once] in the user text inject faults."""

import asyncio
import json
import re
import uuid
from collections import Counter

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="LLM simulator")
seen: Counter[str] = Counter()
DIRECTIVE = re.compile(r"\[sim:([a-z0-9-]+)\]")


@app.get("/v1/models")
async def models() -> dict:
    return {"object": "list", "data": [{"id": "sim/agent", "object": "model"}]}


def chunk(delta: dict, finish: str | None = None) -> str:
    return "data: " + json.dumps({"id": "sim", "object": "chat.completion.chunk",
                                  "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}) + "\n\n"


def usage(prompt: str, completion: str) -> str:
    u = {"prompt_tokens": len(prompt) // 4 + 1, "completion_tokens": len(completion) // 4 + 1}
    return "data: " + json.dumps({"id": "sim", "choices": [], "usage": u}) + "\n\n"


def plan_tools(text: str) -> list[tuple[str, dict]]:
    lowered = text.lower()
    if m := re.search(r"\bT\d+\b", text):
        return [("get_ticket", {"ticket_id": m.group(0)})]
    if "обращени" in lowered:
        return [("create_ticket", {"service_id": "upload", "subject": text[:60], "description": text, "priority": "P2"})]
    if any(w in lowered for w in ("сбой", "статус", "работает")):
        service = "auth" if "вход" in lowered else "upload"
        return [("get_account", {}), ("get_service_status", {"service_id": service})]
    if "тариф" in lowered:
        return [("get_account", {})]
    return [("search_knowledge", {"query": text[:200]})]


def summarize(tool_messages: list[dict]) -> str:
    parts = []
    for m in tool_messages:
        data = json.loads(m["content"])
        if "error" in data:
            parts.append(f"Инструмент вернул ошибку: {data['error']}.")
        elif "results" in data:
            hits = data["results"]
            parts.append(f"Найдено фрагментов: {len(hits)}." + (f" [{hits[0]['document_id']}@v{hits[0]['version']}]" if hits else ""))
        elif "plan" in data:
            parts.append(f"Тариф организации: {data['plan']}.")
        elif "proposal_id" in data:
            parts.append(f"Подготовлено предложение {data['proposal_id']}, нужно подтверждение.")
        elif "status" in data:
            parts.append(f"Статус: {data['status']}.")
    return "Ответ симулятора. " + " ".join(parts)


@app.post("/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()
    messages = body["messages"]
    last_user = max(i for i, m in enumerate(messages) if m["role"] == "user")
    text = messages[last_user]["content"]
    after = messages[last_user + 1:]
    directive = (DIRECTIVE.search(text) or [None, ""])[1]
    seen[f"{directive}:{text}"] += 1
    first = seen[f"{directive}:{text}"] == 1

    if directive == "429-once" and first:
        return JSONResponse({"error": "rate limited"}, status_code=429, headers={"Retry-After": "1"})
    if directive == "429":
        return JSONResponse({"error": "rate limited"}, status_code=429, headers={"Retry-After": "1"})
    if directive == "500-once" and first:
        return JSONResponse({"error": "upstream"}, status_code=500)
    if directive == "hang" or (directive == "hang-once" and first):
        await asyncio.sleep(600)

    tool_results = [m for m in after if m["role"] == "tool"]
    calls: list[tuple[str, dict | str]] = []
    if directive == "loop":
        calls = [("search_knowledge", {"query": "loop"})]
    elif directive == "many-steps":
        calls = [("search_knowledge", {"query": f"step {len(tool_results)}"})]
    elif not tool_results:
        calls = {
            "bad-tool": [("drop_database", {})],
            "bad-args": [("get_ticket", {"ticket_id": "../admin"})],
            "tenant": [("get_ticket", {"ticket_id": "T200", "tenant_id": "borealis"})],
            "bad-json": [("get_account", "{not json")],
        }.get(directive) or plan_tools(text)
    answer = "" if calls else summarize(tool_results)

    async def stream():
        if calls:
            for i, (name, args) in enumerate(calls):
                yield chunk({"role": "assistant", "tool_calls": [{"index": i, "id": f"call_{uuid.uuid4().hex[:8]}",
                    "type": "function", "function": {"name": name, "arguments": ""}}]})
                raw = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
                yield chunk({"tool_calls": [{"index": i, "function": {"arguments": raw}}]})
            yield chunk({}, "tool_calls")
        else:
            words = answer.split(" ")
            delay = 0.1 if directive == "slow" else 0.005
            if directive == "slow":
                words = words + ["слово"] * 20
            for i, w in enumerate(words):
                if directive == "cut" and i == 3:
                    raise RuntimeError("simulated broken stream")
                yield chunk({"content": w + " "})
                await asyncio.sleep(delay)
            yield chunk({}, "stop")
        yield usage(json.dumps(messages, ensure_ascii=False), answer or json.dumps(calls, ensure_ascii=False))
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")
