"""Agent HTTP API: conversations with SSE answers, memory, ticket proposals and their confirmation."""

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app import actions, db, memory, rag
from app.agent import RequestState, run_request
from app.auth import Identity, domain, identity
from app.config import Env, agent_config, index_config
from app.llm import client as llm_client
from app.tools import TOOL_SCHEMA_VERSION

APP_FAULTS = {"stale_vector_memory", "vector_store_down"}


@asynccontextmanager
async def lifespan(_: FastAPI):
    await db.open_db()
    # Requests cut by a restart never become history.
    await db.execute("update requests set status = 'failed', stop_reason = 'interrupted_by_restart',"
                     " finished_at = now() where status = 'running'")
    await memory.ensure_collection()
    yield
    await db.pool.close()


app = FastAPI(title="NimbusDesk support agent", lifespan=lifespan)
Me = Annotated[Identity, Depends(identity)]


class MessageIn(BaseModel, extra="forbid"):
    text: str = Field(min_length=1, max_length=4000)


class FactIn(BaseModel, extra="forbid"):
    key: str = Field(pattern=r"^[a-z0-9_]{1,64}$")
    value: str = Field(min_length=1, max_length=500)


class FactUpdate(BaseModel, extra="forbid"):
    value: str = Field(min_length=1, max_length=500)


class ConfirmIn(BaseModel, extra="forbid"):
    content_sha256: str
    idempotency_key: str = Field(min_length=1, max_length=200)


class IndexIn(BaseModel, extra="forbid"):
    documents: list[dict]
    collection: str | None = None


class SearchIn(BaseModel, extra="forbid"):
    query: str
    collection: str | None = None


class FaultIn(BaseModel, extra="forbid"):
    kind: str
    enabled: bool = True


def admin(x_admin_token: Annotated[str | None, Header()] = None) -> None:
    if not Env.admin_token or x_admin_token != Env.admin_token:
        raise HTTPException(403, "admin token required")


def sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n".encode()


async def own_conversation(ident: Identity, conversation_id: uuid.UUID) -> None:
    row = await db.fetch_one("select 1 from conversations where id = %s and space = %s and user_id = %s",
                             (conversation_id, ident.space, ident.user_id))
    if row is None:
        raise HTTPException(404, "conversation not found")


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "config": agent_config().version}


@app.get("/health/ready")
async def ready() -> dict:
    checks = {}

    async def probe(name, coro):
        t0 = time.perf_counter()
        try:
            detail = await coro or {}
            checks[name] = {"ok": True, "ms": round((time.perf_counter() - t0) * 1000, 1), **detail}
        except Exception as exc:
            checks[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}

    async def pg():
        await db.fetch_one("select 1")

    async def qdrant():
        return {"knowledge_points": (await rag.qdrant().count(rag.knowledge_collection())).count}

    async def dom():
        (await domain.get("/health")).raise_for_status()

    async def llm():
        if not Env.llm_api_key:
            raise RuntimeError("LLM_API_KEY is not set")
        resp = await llm_client.get("/models", headers={"Authorization": f"Bearer {Env.llm_api_key}"}, timeout=10)
        resp.raise_for_status()
        return {"model": agent_config().model.id}

    await asyncio.gather(probe("postgres", pg()), probe("qdrant", qdrant()), probe("domain", dom()), probe("llm", llm()))
    cfg = agent_config()
    return {"ready": all(checks[k]["ok"] for k in ("postgres", "qdrant", "domain")), "llm_available": checks["llm"]["ok"],
            "config": cfg.version, "prompt": cfg.prompt_version, "index": index_config().version,
            "tools": TOOL_SCHEMA_VERSION, "checks": checks}


@app.post("/v1/conversations", status_code=201)
async def create_conversation(ident: Me) -> dict:
    cid = uuid.uuid4()
    await db.execute("insert into conversations (id, space, user_id) values (%s, %s, %s)", (cid, ident.space, ident.user_id))
    return {"id": str(cid)}


@app.get("/v1/conversations/{conversation_id}/messages")
async def list_messages(conversation_id: uuid.UUID, ident: Me) -> list[dict]:
    await own_conversation(ident, conversation_id)
    return await db.fetch_all(
        "select m.role, m.content, m.sources, m.request_id, m.created_at from messages m"
        " join requests r on r.id = m.request_id where m.conversation_id = %s and r.status = 'completed' order by m.id",
        (conversation_id,),
    )


@app.post("/v1/conversations/{conversation_id}/messages")
async def post_message(conversation_id: uuid.UUID, body: MessageIn, ident: Me):
    accepted = time.perf_counter()
    cfg = agent_config()
    await own_conversation(ident, conversation_id)
    request_id = uuid.uuid4()
    try:
        async with db.pool.connection() as conn, conn.transaction():
            await conn.execute(
                "insert into requests (id, conversation_id, space, user_id, status, config_version)"
                " values (%s, %s, %s, %s, 'running', %s)",
                (request_id, conversation_id, ident.space, ident.user_id, cfg.version),
            )
            await conn.execute(
                "insert into messages (conversation_id, request_id, role, content) values (%s, %s, 'user', %s)",
                (conversation_id, request_id, body.text),
            )
            # A proposal is confirmable only until the dialog moves on; a changed text needs a new proposal.
            await conn.execute(
                "update proposals set status = 'superseded' where conversation_id = %s and status = 'pending'",
                (conversation_id,),
            )
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "another request of this conversation is running") from None
    faults = {r["kind"] for r in await db.fetch_all("select kind from space_faults where space = %s", (ident.space,))}
    queue: asyncio.Queue = asyncio.Queue()

    async def emit(event: str, data: dict) -> None:
        await queue.put((event, data))

    task = asyncio.create_task(run_request(
        RequestState(cfg, ident, conversation_id, request_id, body.text, emit, faults, started=accepted)
    ))

    async def stream():
        try:
            yield sse("start", {"request_id": str(request_id), "conversation_id": str(conversation_id),
                                "config_version": cfg.version})
            while True:
                event, data = await queue.get()
                yield sse(event, data)
                if event == "finish":
                    break
        finally:
            # Client gone: stop the agent loop instead of letting it run on.
            if not task.done():
                task.cancel()

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.get("/v1/requests/{request_id}")
async def get_request(request_id: uuid.UUID, ident: Me) -> dict:
    row = await db.fetch_one(
        "select id, conversation_id, status, stop_reason, error, config_version, context_meta, partial_text, ttft_ms, duration_ms,"
        " llm_calls, llm_retries, tool_calls, input_tokens, output_tokens, created_at, finished_at"
        " from requests where id = %s and space = %s and user_id = %s",
        (request_id, ident.space, ident.user_id),
    )
    if row is None:
        raise HTTPException(404, "request not found")
    row["tools"] = await db.fetch_all("select step, name, args, status, error from tool_calls where request_id = %s"
                                      " order by id", (request_id,))
    return row


@app.get("/v1/memory")
async def list_memory(ident: Me) -> list[dict]:
    return await memory.list_facts(ident)


@app.post("/v1/memory", status_code=201)
async def remember(body: FactIn, ident: Me) -> dict:
    return await memory.remember(ident, body.key, body.value)


@app.put("/v1/memory/{key}")
async def update_memory(key: str, body: FactUpdate, ident: Me) -> dict:
    return await memory.update(ident, key, body.value)


@app.delete("/v1/memory/{key}")
async def delete_memory(key: str, ident: Me) -> dict:
    return await memory.delete(ident, key)


@app.get("/v1/conversations/{conversation_id}/proposals")
async def list_proposals(conversation_id: uuid.UUID, ident: Me) -> list[dict]:
    await own_conversation(ident, conversation_id)
    return await db.fetch_all(
        "select id, content, content_sha256, status, ticket_id, created_at from proposals"
        " where conversation_id = %s order by created_at", (conversation_id,),
    )


@app.post("/v1/proposals/{proposal_id}/confirm")
async def confirm_proposal(proposal_id: uuid.UUID, body: ConfirmIn, ident: Me) -> dict:
    return await actions.confirm(ident, proposal_id, body.content_sha256, body.idempotency_key)


@app.post("/admin/index", dependencies=[Depends(admin)])
async def index_knowledge(body: IndexIn) -> dict:
    return await rag.index_documents(body.documents, body.collection)


@app.post("/admin/search", dependencies=[Depends(admin)])
async def admin_search(body: SearchIn) -> dict:
    cfg = agent_config()
    return await rag.search(body.query, cfg.retrieval.top_k, cfg.retrieval.max_chunk_chars, body.collection)


@app.post("/admin/spaces/{space}/faults", dependencies=[Depends(admin)])
async def set_fault(space: str, body: FaultIn) -> dict:
    if not Env.fault_injection:
        raise HTTPException(409, "fault injection is disabled")
    if body.kind not in APP_FAULTS:
        raise HTTPException(422, f"kind must be one of {sorted(APP_FAULTS)}")
    if body.enabled:
        await db.execute("insert into space_faults values (%s, %s) on conflict do nothing", (space, body.kind))
    else:
        await db.execute("delete from space_faults where space = %s and kind = %s", (space, body.kind))
    return {"space": space, "kind": body.kind, "enabled": body.enabled}
