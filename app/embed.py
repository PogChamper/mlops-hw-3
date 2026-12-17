import asyncio
import os
from functools import cache

from fastembed import TextEmbedding

from app.config import index_config


@cache
def model() -> TextEmbedding:
    return TextEmbedding(index_config().embedding_model, cache_dir=os.environ.get("FASTEMBED_CACHE_PATH"))


def dim() -> int:
    return len(embed_query("probe"))


def embed_passages(items: list[tuple[str, str]]) -> list[list[float]]:
    template = index_config().passage_template
    texts = [template.format(title=title, text=text) for title, text in items]
    return [v.tolist() for v in model().embed(texts)]


def embed_query(text: str) -> list[float]:
    return next(iter(model().embed([index_config().query_prefix + text]))).tolist()


async def aembed_query(text: str) -> list[float]:
    return await asyncio.to_thread(embed_query, text)
