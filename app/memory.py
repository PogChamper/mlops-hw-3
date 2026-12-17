"""User memory. Postgres is the source of truth; Qdrant only proposes candidates, which are re-checked on read."""

import uuid
from functools import cache

from fastapi import HTTPException
from qdrant_client import models

from app import db, embed
from app.auth import Identity
from app.config import index_config
from app.rag import VectorStoreUnavailable, match, qdrant


@cache
def collection() -> str:
    cfg = index_config()
    return f"{cfg.memory_collection}_{cfg.version.split('@')[1]}"


def point_id(memory_id: uuid.UUID, version: int) -> str:
    return str(uuid.uuid5(memory_id, str(version)))


async def ensure_collection() -> None:
    client = qdrant()
    if not await client.collection_exists(collection()):
        await client.create_collection(
            collection(), vectors_config=models.VectorParams(size=embed.dim(), distance=models.Distance.COSINE)
        )
        for field in ("space", "user_id", "memory_id"):
            await client.create_payload_index(collection(), field, models.PayloadSchemaType.KEYWORD)


async def stale_index_fault(space: str) -> bool:
    return await db.fetch_one(
        "select 1 from space_faults where space = %s and kind = 'stale_vector_memory'", (space,)
    ) is not None


async def sync_index(row: dict) -> bool:
    """Runs after the Postgres write. False means the index lags; reads stay correct because they re-check Postgres."""
    try:
        if not row["deleted"]:
            # The payload has no fact text: a stale point can only name a row, never leak its value.
            vector = embed.embed_passages([(row["key"], row["value"])])[0]
            await qdrant().upsert(collection(), [models.PointStruct(
                id=point_id(row["id"], row["version"]), vector=vector,
                payload={"memory_id": str(row["id"]), "version": row["version"], "space": row["space"],
                         "user_id": row["user_id"]},
            )])
        if not await stale_index_fault(row["space"]):
            await qdrant().delete(collection(), models.Filter(
                must=[match("memory_id", str(row["id"]))],
                must_not=[] if row["deleted"] else [match("version", row["version"])],
            ))
        return True
    except Exception:
        return False


def view(row: dict) -> dict:
    return {"id": str(row["id"]), "key": row["key"], "value": row["value"], "version": row["version"],
            "deleted": row["deleted"]}


async def remember(ident: Identity, key: str, value: str) -> dict:
    row = await db.fetch_one(
        "insert into memories (id, space, user_id, key, value, version) values (%s, %s, %s, %s, %s, 1)"
        " on conflict (space, user_id, key) do update set value = excluded.value,"
        " version = memories.version + 1, deleted = false, updated_at = now()"
        " where memories.deleted returning *",
        (uuid.uuid4(), ident.space, ident.user_id, key, value),
    )
    if row is None:
        raise HTTPException(409, "fact exists; use update")
    return view(row) | {"indexed": await sync_index(row)}


async def update(ident: Identity, key: str, value: str) -> dict:
    row = await db.fetch_one(
        "update memories set value = %s, version = version + 1, updated_at = now()"
        " where space = %s and user_id = %s and key = %s and not deleted returning *",
        (value, ident.space, ident.user_id, key),
    )
    if row is None:
        raise HTTPException(404, "fact not found")
    return view(row) | {"indexed": await sync_index(row)}


async def delete(ident: Identity, key: str) -> dict:
    row = await db.fetch_one(
        "update memories set deleted = true, version = version + 1, updated_at = now()"
        " where space = %s and user_id = %s and key = %s and not deleted returning *",
        (ident.space, ident.user_id, key),
    )
    if row is None:
        raise HTTPException(404, "fact not found")
    return view(row) | {"indexed": await sync_index(row)}


async def list_facts(ident: Identity) -> list[dict]:
    rows = await db.fetch_all(
        "select * from memories where space = %s and user_id = %s and not deleted order by key",
        (ident.space, ident.user_id),
    )
    return [view(r) for r in rows]


async def recall(ident: Identity, query: str, top_k: int, down: bool = False) -> dict:
    """Owner's candidates from the index; a candidate is used only if Postgres has that exact live version."""
    vector = await embed.aembed_query(query)
    try:
        res = await qdrant(down).query_points(
            collection(), query=vector, limit=top_k * 3, with_payload=True,
            query_filter=models.Filter(must=[match("space", ident.space), match("user_id", ident.user_id)]),
        )
    except Exception as exc:
        raise VectorStoreUnavailable(type(exc).__name__) from exc
    ids = [uuid.UUID(p.payload["memory_id"]) for p in res.points]
    rows = {r["id"]: r for r in await db.fetch_all(
        "select * from memories where id = any(%s) and space = %s and user_id = %s", (ids, ident.space, ident.user_id)
    )}
    facts, dropped = [], []
    for p in res.points:
        row = rows.get(uuid.UUID(p.payload["memory_id"]))
        if row is None or row["deleted"] or row["version"] != p.payload["version"]:
            dropped.append({"memory_id": p.payload["memory_id"], "version": p.payload["version"]})
        elif len(facts) < top_k and all(f["id"] != str(row["id"]) for f in facts):
            facts.append(view(row) | {"score": round(p.score, 4)})
    return {"facts": facts, "dropped": dropped}
