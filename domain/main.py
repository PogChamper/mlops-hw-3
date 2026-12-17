"""NimbusDesk domain API: accounts, service statuses and tickets over service_state.json."""

import asyncio
import hashlib
import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

STATE_FILE = Path(os.environ.get("STATE_FILE", "data/service_state.json"))
ADMIN_TOKEN = os.environ["ADMIN_TOKEN"]
FAULT_INJECTION = os.environ.get("FAULT_INJECTION") == "1"
FAULT_KINDS = {"lost_write_response", "tool_error", "tool_timeout"}

pool = AsyncConnectionPool(os.environ["DOMAIN_DATABASE_URL"], open=False, kwargs={"row_factory": dict_row})


@asynccontextmanager
async def lifespan(_: FastAPI):
    await pool.open()
    async with pool.connection() as conn:
        await conn.execute((Path(__file__).parent / "schema.sql").read_text())
    yield
    await pool.close()


app = FastAPI(title="NimbusDesk domain API", lifespan=lifespan)


class Identity(BaseModel):
    space: str
    user_id: str
    tenant_id: str


class TicketIn(BaseModel, extra="forbid"):
    service_id: str = Field(pattern=r"^[a-z]{2,20}$")
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=2000)
    priority: Literal["P1", "P2", "P3"]


class SpaceIn(BaseModel, extra="forbid"):
    tokens: dict[str, str] | None = None


class FaultIn(BaseModel, extra="forbid"):
    kind: str
    count: int = Field(default=1, ge=0, le=100)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def identity(authorization: Annotated[str | None, Header()] = None) -> Identity:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    async with pool.connection() as conn:
        cur = await conn.execute(
            "select i.* from tokens t join identities i using (space, user_id) where t.token_sha256 = %s",
            (sha256(authorization.removeprefix("Bearer ")),),
        )
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(401, "unknown token")
    return Identity(**row)


def admin(x_admin_token: Annotated[str | None, Header()] = None) -> None:
    if not x_admin_token or not secrets.compare_digest(x_admin_token, ADMIN_TOKEN):
        raise HTTPException(403, "admin token required")


async def take_fault(space: str, kind: str) -> bool:
    if not FAULT_INJECTION:
        return False
    async with pool.connection() as conn:
        cur = await conn.execute(
            "update faults set remaining = remaining - 1 where space = %s and kind = %s and remaining > 0 returning 1",
            (space, kind),
        )
        return await cur.fetchone() is not None


async def read_faults(space: str) -> None:
    if await take_fault(space, "tool_error"):
        raise HTTPException(503, "injected failure")
    if await take_fault(space, "tool_timeout"):
        await asyncio.sleep(30)


Me = Annotated[Identity, Depends(identity)]


@app.get("/health")
async def health() -> dict:
    async with pool.connection() as conn:
        await conn.execute("select 1")
    return {"status": "ok"}


@app.get("/v1/me")
async def me(ident: Me) -> Identity:
    return ident


@app.get("/v1/account")
async def account(ident: Me) -> dict:
    await read_faults(ident.space)
    async with pool.connection() as conn:
        cur = await conn.execute(
            "select tenant_id, name, plan, region, storage_used_gib, storage_limit_gib"
            " from accounts where space = %s and tenant_id = %s",
            (ident.space, ident.tenant_id),
        )
        return await cur.fetchone()


@app.get("/v1/services/{service_id}/status")
async def service_status(service_id: str, ident: Me) -> dict:
    await read_faults(ident.space)
    async with pool.connection() as conn:
        cur = await conn.execute(
            "select s.service_id, s.region, s.status, s.incident_id, s.description"
            " from service_statuses s join accounts a on a.space = s.space and a.region = s.region"
            " where s.space = %s and a.tenant_id = %s and s.service_id = %s",
            (ident.space, ident.tenant_id, service_id),
        )
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(404, "unknown service")
    return row


@app.get("/v1/tickets/{ticket_id}")
async def get_ticket(ticket_id: str, ident: Me) -> dict:
    await read_faults(ident.space)
    async with pool.connection() as conn:
        cur = await conn.execute(
            "select ticket_id, user_id, tenant_id, service_id, subject, description, priority, status"
            " from tickets where space = %s and ticket_id = %s",
            (ident.space, ticket_id),
        )
        row = await cur.fetchone()
    if row is None or row["user_id"] != ident.user_id:
        # Same answer for "absent" and "not yours": existence of foreign tickets is not disclosed.
        raise HTTPException(404, "ticket not found")
    return row


@app.post("/v1/tickets", status_code=201)
async def create_ticket(
    body: TicketIn,
    ident: Me,
    request: Request,
    idempotency_key: Annotated[str | None, Header(min_length=8, max_length=200)] = None,
):
    if idempotency_key is None:
        raise HTTPException(400, "Idempotency-Key header required")
    body_hash = sha256(body.model_dump_json())
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "insert into idempotency (space, user_id, key, body_sha256) values (%s, %s, %s, %s)"
            " on conflict do nothing returning 1",
            (ident.space, ident.user_id, idempotency_key, body_hash),
        )
        if await cur.fetchone() is None:
            cur = await conn.execute(
                "select i.body_sha256, t.* from idempotency i join tickets t"
                " on t.space = i.space and t.ticket_id = i.ticket_id"
                " where i.space = %s and i.user_id = %s and i.key = %s",
                (ident.space, ident.user_id, idempotency_key),
            )
            prior = await cur.fetchone()
            if prior["body_sha256"] != body_hash:
                raise HTTPException(409, "Idempotency-Key reused with a different body")
            await lose_response_if_injected(ident.space, request)
            return JSONResponse(ticket_view(prior), status_code=200, headers={"Idempotent-Replay": "true"})
        cur = await conn.execute(
            "select 1 from service_statuses where space = %s and service_id = %s", (ident.space, body.service_id)
        )
        if await cur.fetchone() is None:
            raise HTTPException(422, "unknown service_id")
        cur = await conn.execute(
            "insert into tickets (space, ticket_id, user_id, tenant_id, service_id, subject, description, priority, status)"
            " values (%s, 'T' || nextval('ticket_seq'), %s, %s, %s, %s, %s, %s, 'open') returning *",
            (ident.space, ident.user_id, ident.tenant_id, body.service_id, body.subject, body.description, body.priority),
        )
        ticket = await cur.fetchone()
        await conn.execute(
            "update idempotency set ticket_id = %s where space = %s and user_id = %s and key = %s",
            (ticket["ticket_id"], ident.space, ident.user_id, idempotency_key),
        )
    await lose_response_if_injected(ident.space, request)
    return ticket_view(ticket)


async def lose_response_if_injected(space: str, request: Request) -> None:
    if await take_fault(space, "lost_write_response"):
        request.state.drop_response = True


def ticket_view(row: dict) -> dict:
    keys = ("ticket_id", "user_id", "tenant_id", "service_id", "subject", "description", "priority", "status")
    return {k: row[k] for k in keys}


@app.post("/admin/spaces/{space}", dependencies=[Depends(admin)])
async def seed_space(space: str, body: SpaceIn) -> dict:
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    users = [i["user_id"] for i in state["identities"]]
    tokens = body.tokens or {u: secrets.token_urlsafe(24) for u in users}
    if set(tokens) - set(users):
        raise HTTPException(422, "unknown identity in tokens")
    # Inserts skip existing rows: reseeding keeps created tickets and the current state.
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("insert into spaces (space) values (%s) on conflict do nothing", (space,))
        for i in state["identities"]:
            await conn.execute(
                "insert into identities values (%s, %s, %s) on conflict do nothing",
                (space, i["user_id"], i["tenant_id"]),
            )
        for a in state["accounts"]:
            await conn.execute(
                "insert into accounts values (%s, %s, %s, %s, %s, %s, %s) on conflict do nothing",
                (space, a["tenant_id"], a["name"], a["plan"], a["region"], a["storage_used_gib"], a["storage_limit_gib"]),
            )
        for s in state["service_statuses"]:
            await conn.execute(
                "insert into service_statuses values (%s, %s, %s, %s, %s, %s) on conflict do nothing",
                (space, s["service_id"], s["region"], s["status"], s["incident_id"], s["description"]),
            )
        for t in state["tickets"]:
            await conn.execute(
                "insert into tickets (space, ticket_id, user_id, tenant_id, service_id, subject, description, priority, status)"
                " values (%s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict do nothing",
                (space, t["ticket_id"], t["user_id"], t["tenant_id"], t["service_id"], t["subject"],
                 t["description"], t["priority"], t["status"]),
            )
        for user_id, token in tokens.items():
            await conn.execute(
                "insert into tokens values (%s, %s, %s) on conflict do nothing", (sha256(token), space, user_id)
            )
    return {"space": space, "tokens": tokens}


@app.post("/admin/spaces/{space}/faults", dependencies=[Depends(admin)])
async def set_fault(space: str, body: FaultIn) -> dict:
    if not FAULT_INJECTION:
        raise HTTPException(409, "fault injection is disabled")
    if body.kind not in FAULT_KINDS:
        raise HTTPException(422, f"kind must be one of {sorted(FAULT_KINDS)}")
    async with pool.connection() as conn:
        await conn.execute(
            "insert into faults values (%s, %s, %s) on conflict (space, kind) do update set remaining = excluded.remaining",
            (space, body.kind, body.count),
        )
    return {"space": space, "kind": body.kind, "remaining": body.count}


@app.get("/admin/spaces/{space}/tickets", dependencies=[Depends(admin)])
async def space_tickets(space: str) -> list[dict]:
    async with pool.connection() as conn:
        cur = await conn.execute("select * from tickets where space = %s order by created_at, ticket_id", (space,))
        return [ticket_view(r) for r in await cur.fetchall()]


class DropResponse:
    """Commits the write, then closes the connection before the body: a lost write response."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        scope.setdefault("state", {})
        held = []

        async def hold(message):
            if scope["state"].get("drop_response"):
                held.append(message)
            else:
                await send(message)

        await self.inner(scope, receive, hold)
        if held:
            await send({"type": "http.response.start", "status": 201, "headers": [(b"content-length", b"1024")]})


asgi = DropResponse(app)
