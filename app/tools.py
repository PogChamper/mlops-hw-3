import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, ValidationError

from app import actions, rag
from app.auth import Identity, domain

ServiceId = Literal["upload", "auth", "search"]


class SearchKnowledgeArgs(BaseModel, extra="forbid"):
    query: str = Field(min_length=2, max_length=300, description="Поисковый запрос по документации")


class NoArgs(BaseModel, extra="forbid"):
    pass


class ServiceStatusArgs(BaseModel, extra="forbid"):
    service_id: ServiceId


class TicketArgs(BaseModel, extra="forbid"):
    ticket_id: str = Field(pattern=r"^T\d{1,8}$", description="Идентификатор обращения, например T100")


class CreateTicketArgs(BaseModel, extra="forbid"):
    service_id: ServiceId
    subject: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=3, max_length=2000)
    priority: Literal["P1", "P2", "P3"] = Field(description="P1 только при подтвержденной API полной недоступности")


class Hit(BaseModel):
    document_id: str
    version: int
    chunk_id: str
    cite: str
    title: str
    score: float
    text: str
    trust: Literal["untrusted"] | None = None


class SearchResult(BaseModel):
    results: list[Hit]
    index_version: str
    top_k: int


class Account(BaseModel):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: int
    storage_limit_gib: int


class ServiceStatus(BaseModel):
    service_id: str
    region: str
    status: Literal["operational", "degraded", "outage"]
    incident_id: str | None
    description: str


class Ticket(BaseModel):
    ticket_id: str
    user_id: str
    tenant_id: str
    service_id: str
    subject: str
    description: str
    priority: str
    status: str


class Proposal(BaseModel):
    proposal_id: str
    status: Literal["awaiting_confirmation"]
    content: CreateTicketArgs
    content_sha256: str


TOOLS: dict[str, tuple[str, type[BaseModel], type[BaseModel]]] = {
    "search_knowledge": ("Поиск по действующей общедоступной документации NimbusDesk.",
                         SearchKnowledgeArgs, SearchResult),
    "get_account": ("Тариф, регион и занятость хранилища организации текущего пользователя.", NoArgs, Account),
    "get_service_status": ("Текущее состояние сервиса в регионе организации пользователя.",
                           ServiceStatusArgs, ServiceStatus),
    "get_ticket": ("Состояние обращения текущего пользователя.", TicketArgs, Ticket),
    "create_ticket": ("Подготовить предложение обращения в поддержку. Обращение создается только после "
                      "отдельного подтверждения пользователем.", CreateTicketArgs, Proposal),
}

TOOL_SPECS = [
    {"type": "function", "function": {"name": name, "description": desc, "parameters": args.model_json_schema()}}
    for name, (desc, args, _) in TOOLS.items()
]
TOOL_SCHEMA_VERSION = "tools@" + hashlib.sha256(json.dumps(
    [TOOL_SPECS, [res.model_json_schema() for _, _, res in TOOLS.values()]], sort_keys=True
).encode()).hexdigest()[:10]


@dataclass
class ToolContext:
    ident: Identity
    request_id: UUID
    conversation_id: UUID
    top_k: int
    max_chunk_chars: int
    timeout_s: float
    faults: set[str] = field(default_factory=set)


@dataclass
class ToolOutcome:
    status: Literal["ok", "rejected", "error"]
    args: dict | None
    result: dict | None = None
    error: str | None = None
    duration_ms: float = 0.0

    def for_model(self) -> str:
        if self.status == "ok":
            return json.dumps(self.result, ensure_ascii=False)
        return json.dumps({"error": self.error}, ensure_ascii=False)


class ToolFailure(Exception):
    pass


async def call_domain(ctx: ToolContext, path: str) -> dict:
    """GET with the user's own token: the domain API decides tenant and ownership. One retry on 5xx or network error."""
    for attempt in range(2):
        try:
            resp = await domain.get(path, headers={"Authorization": f"Bearer {ctx.ident.token}"})
        except httpx.TransportError as exc:
            if attempt or isinstance(exc, httpx.TimeoutException):
                raise ToolFailure(f"domain_unavailable: {type(exc).__name__}") from exc
            continue
        if resp.status_code == 404:
            raise ToolFailure("not_found_or_not_visible")
        if resp.status_code >= 500 and not attempt:
            continue
        if resp.status_code != 200:
            raise ToolFailure(f"domain_error: HTTP {resp.status_code}")
        return resp.json()
    raise ToolFailure("domain_unavailable")


async def run(ctx: ToolContext, name: str, args: BaseModel) -> dict:
    match name:
        case "search_knowledge":
            return await rag.search(args.query, ctx.top_k, ctx.max_chunk_chars, down="vector_store_down" in ctx.faults)
        case "get_account":
            return await call_domain(ctx, "/v1/account")
        case "get_service_status":
            return await call_domain(ctx, f"/v1/services/{args.service_id}/status")
        case "get_ticket":
            return await call_domain(ctx, f"/v1/tickets/{args.ticket_id}")
        case "create_ticket":
            return await actions.propose(ctx.ident, ctx.conversation_id, ctx.request_id, args.model_dump())
    raise AssertionError(name)


async def execute(ctx: ToolContext, name: str, raw_args: str) -> ToolOutcome:
    started = time.perf_counter()
    if name not in TOOLS:
        return ToolOutcome("rejected", None, error=f"unknown_tool: {name}")
    try:
        parsed = json.loads(raw_args or "{}")
    except json.JSONDecodeError:
        return ToolOutcome("rejected", None, error="invalid_json_arguments")
    _, args_model, result_model = TOOLS[name]
    try:
        args = args_model.model_validate(parsed)
    except ValidationError as exc:
        details = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'args'}: {e['msg']}" for e in exc.errors())
        args_seen = parsed if isinstance(parsed, dict) else None
        return ToolOutcome("rejected", args_seen, error=f"invalid_arguments: {details}")
    try:
        async with asyncio.timeout(ctx.timeout_s):
            result = result_model.model_validate(await run(ctx, name, args)).model_dump(exclude_none=True)
    except ToolFailure as exc:
        return ToolOutcome("error", args.model_dump(), error=str(exc), duration_ms=elapsed(started))
    except rag.VectorStoreUnavailable as exc:
        return ToolOutcome("error", args.model_dump(), error=f"knowledge_base_unavailable: {exc}",
                           duration_ms=elapsed(started))
    except TimeoutError:
        return ToolOutcome("error", args.model_dump(), error="tool_timeout", duration_ms=elapsed(started))
    return ToolOutcome("ok", args.model_dump(), result=result, duration_ms=elapsed(started))


def elapsed(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)
