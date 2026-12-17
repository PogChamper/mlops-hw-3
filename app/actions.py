"""Ticket creation in two steps: the agent prepares a proposal, the user confirms that exact proposal."""

import hashlib
import json
import uuid
from datetime import datetime, timezone

import httpx
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from app import db
from app.auth import Identity, domain


def content_hash(content: dict) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


async def propose(ident: Identity, conversation_id: uuid.UUID, request_id: uuid.UUID, content: dict) -> dict:
    proposal_id = uuid.uuid4()
    sha = content_hash(content)
    async with db.pool.connection() as conn, conn.transaction():
        # A changed proposal replaces the pending one: confirming the old id later is rejected.
        await conn.execute(
            "update proposals set status = 'superseded' where conversation_id = %s and status = 'pending'",
            (conversation_id,),
        )
        await conn.execute(
            "insert into proposals (id, space, user_id, conversation_id, request_id, content, content_sha256, status)"
            " values (%s, %s, %s, %s, %s, %s, %s, 'pending')",
            (proposal_id, ident.space, ident.user_id, conversation_id, request_id, Jsonb(content), sha),
        )
    return {"proposal_id": str(proposal_id), "status": "awaiting_confirmation", "content": content,
            "content_sha256": sha}


async def get_proposal(ident: Identity, proposal_id: uuid.UUID) -> dict:
    row = await db.fetch_one(
        "select * from proposals where id = %s and space = %s and user_id = %s", (proposal_id, ident.space, ident.user_id)
    )
    if row is None:
        raise HTTPException(404, "proposal not found")
    return row


async def confirm(ident: Identity, proposal_id: uuid.UUID, content_sha256: str, idempotency_key: str) -> dict:
    """Idempotency scope: (space, user, key). Same key and proposal replays the result; another proposal gets 409.

    Every call and every write attempt is appended to action_keys.attempts: this is the trace of the write.
    """
    prop = await get_proposal(ident, proposal_id)
    if content_sha256 != prop["content_sha256"]:
        raise HTTPException(409, "content hash does not match the proposal")
    async with db.pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "insert into action_keys (space, user_id, key, proposal_id, status) values (%s, %s, %s, %s, 'in_progress')"
            " on conflict do nothing returning *",
            (ident.space, ident.user_id, idempotency_key, proposal_id),
        )
        key_row = await cur.fetchone()
        if key_row is None:
            cur = await conn.execute(
                "select * from action_keys where space = %s and user_id = %s and key = %s for update",
                (ident.space, ident.user_id, idempotency_key),
            )
            key_row = await cur.fetchone()
            if key_row["proposal_id"] != proposal_id:
                raise HTTPException(409, "idempotency key already used for another proposal")
            if key_row["status"] == "done":
                await log_attempts(conn, ident, idempotency_key, [event("stored result returned")])
                return {"ticket": key_row["ticket"], "replayed": True}
        elif prop["status"] != "pending":
            raise HTTPException(409, f"proposal is {prop['status']}")
    attempts: list[dict] = []
    try:
        ticket = await create_remote(ident, prop, attempts)
    finally:
        async with db.pool.connection() as conn:
            await log_attempts(conn, ident, idempotency_key, attempts)
    if ticket is None:
        raise HTTPException(502, "ticket outcome unknown; repeat with the same idempotency_key")
    async with db.pool.connection() as conn, conn.transaction():
        await conn.execute(
            "update action_keys set status = 'done', ticket = %s where space = %s and user_id = %s and key = %s",
            (Jsonb(ticket), ident.space, ident.user_id, idempotency_key),
        )
        await conn.execute(
            "update proposals set status = 'confirmed', ticket_id = %s where id = %s", (ticket["ticket_id"], proposal_id)
        )
    return {"ticket": ticket, "replayed": False}


def event(result: str) -> dict:
    return {"at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "result": result}


async def log_attempts(conn, ident: Identity, key: str, events: list[dict]) -> None:
    await conn.execute(
        "update action_keys set attempts = attempts || %s where space = %s and user_id = %s and key = %s",
        (Jsonb(events), ident.space, ident.user_id, key),
    )


async def create_remote(ident: Identity, prop: dict, attempts: list[dict]) -> dict | None:
    """Up to 3 POSTs with a key derived from the proposal: every retry of this proposal maps to one ticket."""
    headers = {"Authorization": f"Bearer {ident.token}", "Idempotency-Key": f"proposal-{prop['id']}"}
    for _ in range(3):
        try:
            resp = await domain.post("/v1/tickets", json=prop["content"], headers=headers)
        except httpx.TransportError as exc:
            attempts.append(event(f"response lost: {type(exc).__name__}"))
            continue
        attempts.append(event(f"HTTP {resp.status_code}" + (" replay" if resp.headers.get("Idempotent-Replay") else "")))
        if resp.status_code in (200, 201):
            return resp.json()
        if resp.status_code < 500:
            raise HTTPException(502, f"domain rejected ticket: HTTP {resp.status_code} {resp.text[:200]}")
    return None
