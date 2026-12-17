import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
USERS = ("alice", "anton", "olga", "boris")


def load_env() -> dict[str, str]:
    env = {}
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    return env


ENV = load_env()
APP_URL = os.environ.get("APP_URL", "http://127.0.0.1:8000")
DOMAIN_URL = os.environ.get("DOMAIN_URL", "http://127.0.0.1:8001")
PG_DSN = f"postgresql://nimbus:{ENV.get('POSTGRES_PASSWORD', '')}@127.0.0.1:55432/app"
ADMIN = {"X-Admin-Token": ENV.get("ADMIN_TOKEN", "")}


def main_tokens() -> dict[str, str]:
    return {u: ENV[f"TOKEN_{u.upper()}"] for u in USERS}


def client(base_url: str = APP_URL, timeout: float = 30) -> httpx.Client:
    return httpx.Client(base_url=base_url, timeout=timeout, trust_env=False)


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@dataclass
class ChatResult:
    status_code: int
    answer: str = ""
    events: list[tuple[str, dict]] = field(default_factory=list)
    finish: dict | None = None
    request_id: str | None = None
    ttft_ms: float | None = None
    duration_ms: float = 0.0
    error: str | None = None

    @property
    def status(self) -> str:
        return self.finish["status"] if self.finish else (self.error or f"http_{self.status_code}")


def chat(http: httpx.Client, token: str, conversation_id: str, text: str, timeout: float = 180) -> ChatResult:
    """Send one message and read the SSE stream. Client TTFT counts only the first non-empty text event."""
    t0 = time.perf_counter()
    result = ChatResult(status_code=0)
    try:
        with http.stream("POST", f"/v1/conversations/{conversation_id}/messages", json={"text": text},
                         headers=auth(token), timeout=timeout) as resp:
            result.status_code = resp.status_code
            if resp.status_code != 200:
                result.error = f"http_{resp.status_code}: {resp.read().decode()[:300]}"
                return result
            event = "message"
            for line in resp.iter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data = json.loads(line[5:])
                    result.events.append((event, data))
                    if event == "start":
                        result.request_id = data["request_id"]
                    elif event == "text":
                        if result.ttft_ms is None and data["text"].strip():
                            result.ttft_ms = round((time.perf_counter() - t0) * 1000, 1)
                        result.answer += data["text"]
                    elif event == "finish":
                        result.finish = data
    except httpx.HTTPError as exc:
        result.error = f"transport: {type(exc).__name__}"
    result.duration_ms = round((time.perf_counter() - t0) * 1000, 1)
    return result
