import os
import uuid

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from scripts.common import ADMIN, DOMAIN_URL, PG_DSN, auth, chat

SIM_URL = os.environ.get("SIM_APP_URL", "http://127.0.0.1:8090")


@pytest.fixture(scope="session")
def http():
    with httpx.Client(base_url=SIM_URL, timeout=60, trust_env=False) as c:
        yield c


@pytest.fixture(scope="session")
def dom():
    with httpx.Client(base_url=DOMAIN_URL, timeout=30, trust_env=False) as c:
        yield c


@pytest.fixture(scope="session")
def pg():
    with psycopg.connect(PG_DSN, row_factory=dict_row, autocommit=True) as conn:
        yield conn


class Space:
    """A fresh copy of the initial NimbusDesk state with its own tokens."""

    def __init__(self, http, dom, pg):
        self.http, self.dom, self.pg = http, dom, pg
        self.name = f"test-{uuid.uuid4().hex[:10]}"
        self.tokens = dom.post(f"/admin/spaces/{self.name}", json={}, headers=ADMIN).raise_for_status().json()["tokens"]

    def h(self, user: str) -> dict:
        return auth(self.tokens[user])

    def conversation(self, user: str = "alice") -> str:
        return self.http.post("/v1/conversations", headers=self.h(user)).raise_for_status().json()["id"]

    def chat(self, text: str, user: str = "alice", conversation: str | None = None):
        return chat(self.http, self.tokens[user], conversation or self.conversation(user), text, timeout=60)

    def request(self, request_id: str, user: str = "alice") -> dict:
        return self.http.get(f"/v1/requests/{request_id}", headers=self.h(user)).raise_for_status().json()

    def model_context(self, request_id: str) -> str:
        rows = self.pg.execute("select context::text from llm_calls where request_id = %s", (request_id,)).fetchall()
        return " ".join(r["context"] for r in rows)

    def app_fault(self, kind: str) -> None:
        self.http.post(f"/admin/spaces/{self.name}/faults", json={"kind": kind}, headers=ADMIN).raise_for_status()

    def domain_fault(self, kind: str, count: int = 1) -> None:
        self.dom.post(f"/admin/spaces/{self.name}/faults", json={"kind": kind, "count": count},
                      headers=ADMIN).raise_for_status()

    def tickets(self) -> list[dict]:
        return self.dom.get(f"/admin/spaces/{self.name}/tickets", headers=ADMIN).json()


@pytest.fixture
def space(http, dom, pg) -> Space:
    return Space(http, dom, pg)
