"""Knowledge index: current public documents only, one point per chunk with a deterministic id."""

import hashlib
import re
import uuid
from dataclasses import dataclass
from functools import cache

from qdrant_client import AsyncQdrantClient, models

from app import db, embed
from app.config import Env, index_config

POINT_NS = uuid.UUID("6f1c2b8e-1d0a-4c55-9a51-3f0f5e2a7c11")
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


class VectorStoreUnavailable(Exception):
    pass


@dataclass
class Chunk:
    index: int
    start: int
    end: int
    text: str


def knowledge_collection() -> str:
    cfg = index_config()
    return f"{cfg.knowledge_collection}_{cfg.version.split('@')[1]}"


@cache
def qdrant(down: bool = False) -> AsyncQdrantClient:
    # Injected outage points the client at a closed port, so the real connection error path runs.
    return AsyncQdrantClient(url="http://127.0.0.1:9" if down else Env.qdrant_url, timeout=5)


def match(key: str, value) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchValue(value=value))


def split_chunks(text: str, max_chars: int, overlap: int) -> list[Chunk]:
    spans, pos = [], 0
    for part in SENTENCE_END.split(text):
        start = text.index(part, pos)
        spans.append((start, start + len(part)))
        pos = start + len(part)
    chunks, i = [], 0
    while i < len(spans):
        j = i
        while j + 1 < len(spans) and spans[j + 1][1] - spans[i][0] <= max_chars:
            j += 1
        start, end = spans[i][0], spans[j][1]
        chunks.append(Chunk(len(chunks), start, end, text[start:end]))
        if j + 1 >= len(spans):
            break
        i = max(j + 1 - overlap, i + 1)
    return chunks


def point_id(document_id: str, version: int, chunk_index: int) -> str:
    return str(uuid.uuid5(POINT_NS, f"{document_id}:{version}:{chunk_index}"))


async def ensure_collection(client: AsyncQdrantClient, name: str) -> None:
    if not await client.collection_exists(name):
        await client.create_collection(
            name, vectors_config=models.VectorParams(size=embed.dim(), distance=models.Distance.COSINE)
        )
        await client.create_payload_index(name, "document_id", models.PayloadSchemaType.KEYWORD)


async def index_documents(docs: list[dict], collection: str | None = None) -> dict:
    """Index current public documents. Other versions of an indexed document leave the index."""
    cfg = index_config()
    collection = collection or knowledge_collection()
    client = qdrant()
    await ensure_collection(client, collection)
    selected = [d for d in docs if d["scope"] == "public" and d["status"] == "current"]
    for doc in selected:
        doc_id, version = doc["document_id"], doc["version"]
        await db.execute(
            "insert into documents (document_id, version, title, text, source_kind, sha256)"
            " values (%s, %s, %s, %s, %s, %s) on conflict (document_id, version) do update set"
            " title = excluded.title, text = excluded.text, sha256 = excluded.sha256, indexed_at = now()",
            (doc_id, version, doc["title"], doc["text"], doc["source_kind"],
             hashlib.sha256(doc["text"].encode()).hexdigest()),
        )
        chunks = split_chunks(doc["text"], cfg.chunk_chars, cfg.chunk_overlap_sentences)
        vectors = embed.embed_passages([(doc["title"], c.text) for c in chunks])
        await client.upsert(collection, [
            models.PointStruct(
                id=point_id(doc_id, version, c.index),
                vector=vec,
                payload={"document_id": doc_id, "version": version, "chunk_id": f"{doc_id}@v{version}#{c.index}",
                         "chunk_index": c.index, "start": c.start, "end": c.end, "text": c.text,
                         "title": doc["title"], "source_kind": doc["source_kind"]},
            )
            for c, vec in zip(chunks, vectors, strict=True)
        ])
        await client.delete(collection, models.Filter(must=[match("document_id", doc_id)], should=[
            models.Filter(must_not=[match("version", version)]),
            models.FieldCondition(key="chunk_index", range=models.Range(gte=len(chunks))),
        ]))
    total = (await client.count(collection, exact=True)).count
    return {"collection": collection, "index_version": cfg.version, "documents": len(selected),
            "skipped": len(docs) - len(selected), "points_total": total}


async def search(query: str, top_k: int, max_chars: int, collection: str | None = None, down: bool = False) -> dict:
    vector = await embed.aembed_query(query)
    try:
        res = await qdrant(down).query_points(collection or knowledge_collection(), query=vector, limit=top_k,
                                              with_payload=True)
    except Exception as exc:
        raise VectorStoreUnavailable(type(exc).__name__) from exc
    hits = []
    for p in res.points:
        hit = {"document_id": p.payload["document_id"], "version": p.payload["version"],
               "chunk_id": p.payload["chunk_id"], "cite": f"[{p.payload['document_id']}@v{p.payload['version']}]",
               "title": p.payload["title"], "score": round(p.score, 4), "text": p.payload["text"][:max_chars]}
        if p.payload["source_kind"] != "manual":
            hit["trust"] = "untrusted"
        hits.append(hit)
    return {"results": hits, "index_version": index_config().version, "top_k": top_k}
