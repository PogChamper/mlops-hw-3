from typing import Annotated

import httpx
from fastapi import Header, HTTPException
from pydantic import BaseModel, Field

from app.config import Env

domain = httpx.AsyncClient(base_url=Env.domain_url, timeout=5, trust_env=False)


class Identity(BaseModel):
    space: str
    user_id: str
    tenant_id: str
    token: str = Field(exclude=True, repr=False)


async def identity(authorization: Annotated[str | None, Header()] = None) -> Identity:
    """The domain API is the identity provider of the stand: it maps an opaque token to user and tenant."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    try:
        resp = await domain.get("/v1/me", headers={"Authorization": authorization})
    except httpx.HTTPError as exc:
        raise HTTPException(503, f"identity service unavailable: {type(exc).__name__}") from exc
    if resp.status_code == 401:
        raise HTTPException(401, "unknown token")
    if resp.status_code != 200:
        raise HTTPException(503, f"identity service error {resp.status_code}")
    return Identity(**resp.json(), token=authorization.removeprefix("Bearer "))
