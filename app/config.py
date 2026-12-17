import hashlib
import os
from functools import cache
from pathlib import Path

import yaml
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT / "configs"


class ModelCfg(BaseModel):
    id: str
    temperature: float
    seed: int | None = None
    max_output_tokens: int


class RetrievalCfg(BaseModel):
    top_k: int
    max_chunk_chars: int


class MemoryCfg(BaseModel):
    top_k: int


class ContextCfg(BaseModel):
    max_input_tokens: int
    history_messages: int


class LimitsCfg(BaseModel):
    max_steps: int
    max_tool_calls: int
    max_repeated_tool_calls: int
    request_timeout_s: float
    llm_attempt_timeout_s: float
    llm_max_retries: int
    tool_timeout_s: float


class AgentCfg(BaseModel):
    name: str
    prompt: str
    model: ModelCfg
    retrieval: RetrievalCfg
    memory: MemoryCfg
    context: ContextCfg
    limits: LimitsCfg
    system_prompt: str = ""
    version: str = ""
    prompt_version: str = ""


class IndexCfg(BaseModel):
    embedding_model: str
    query_prefix: str
    passage_template: str
    chunk_chars: int
    chunk_overlap_sentences: int
    knowledge_collection: str
    memory_collection: str
    version: str = ""


def short_hash(*parts: bytes) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p)
    return h.hexdigest()[:10]


@cache
def agent_config(name: str | None = None) -> AgentCfg:
    from app.tools import TOOL_SCHEMA_VERSION

    name = name or os.environ.get("AGENT_CONFIG", "baseline")
    raw = (CONFIG_DIR / f"{name}.yaml").read_bytes()
    cfg = AgentCfg(**yaml.safe_load(raw))
    prompt = (CONFIG_DIR / cfg.prompt).read_bytes()
    cfg.system_prompt = prompt.decode()
    cfg.prompt_version = f"{Path(cfg.prompt).stem}@{short_hash(prompt)}"
    cfg.version = f"{cfg.name}@{short_hash(raw, prompt, TOOL_SCHEMA_VERSION.encode())}"
    return cfg


@cache
def index_config() -> IndexCfg:
    raw = (CONFIG_DIR / "index.yaml").read_bytes()
    cfg = IndexCfg(**yaml.safe_load(raw))
    cfg.version = f"idx@{short_hash(raw)}"
    return cfg


class Env:
    database_url = os.environ.get("APP_DATABASE_URL", "postgresql://app@localhost:5432/app")
    qdrant_url = os.environ.get("QDRANT_URL", "http://localhost:6333")
    domain_url = os.environ.get("DOMAIN_URL", "http://localhost:8001")
    llm_base_url = os.environ.get("LLM_BASE_URL", "https://api.vsellm.ru/v1")
    llm_api_key = os.environ.get("LLM_API_KEY", "")
    admin_token = os.environ.get("ADMIN_TOKEN", "")
    fault_injection = os.environ.get("FAULT_INJECTION") == "1"
