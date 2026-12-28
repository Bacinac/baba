"""Where the installation is.

One consumer so far: a floodlight's device timer is the night at the site,
sunset to sunrise (`camera_ctl.lamp_rail`). It lives in `app_settings`, set
either by the house (DIDA, over its peer key, from the zone it places this
install in) or, where no house speaks for it, by an admin in Settings → System.
Once the house has set it, it is the house's: a person's write is refused
rather than silently overwritten by the house's next one.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from baba_api.audit import write_audit
from baba_api.auth import AuthUser, current_user
from baba_api.camera_ctl import SITE_KEY

site_router = APIRouter(tags=["system"])


class Site(BaseModel):
    # Degrees, north and east positive.
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class StoredSite(Site):
    # The peer that keeps it, or None when a person entered it.
    source: str | None = None


async def _stored(pool) -> StoredSite | None:
    raw = await pool.fetchval("SELECT value FROM app_settings WHERE key = $1", SITE_KEY)
    if raw is None:
        return None
    return StoredSite.model_validate(json.loads(raw) if isinstance(raw, str) else raw)


@site_router.get("/system/site", response_model=StoredSite | None)
async def get_site(request: Request) -> StoredSite | None:
    return await _stored(request.app.state.pool)


@site_router.put("/system/site", response_model=StoredSite)
async def put_site(
    payload: Site, request: Request, user: AuthUser = Depends(current_user)
) -> StoredSite:
    pool = request.app.state.pool
    before = await _stored(pool)
    source = user.username.removeprefix("peer:") if user.is_peer else None
    if source is None and before is not None and before.source is not None:
        raise HTTPException(409, f"the site's position comes from {before.source}")
    site = StoredSite(lat=payload.lat, lon=payload.lon, source=source)
    # The house sends its position on every round; only a change is a write.
    if site == before:
        return site
    await pool.execute(
        """
        INSERT INTO app_settings (key, value) VALUES ($1, $2::jsonb)
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
        """,
        SITE_KEY,
        site.model_dump_json(),
    )
    await write_audit(
        pool,
        user=user,
        resource_type="settings",
        op="update",
        resource_id=None,
        payload={"site": site.model_dump()},
    )
    # The armed lamps get the new night now, not at the keeper's next round.
    request.app.state.lamp_rails_wake.set()
    return site


@site_router.delete("/system/site/source", response_model=StoredSite | None)
async def release_site(
    request: Request, user: AuthUser = Depends(current_user)
) -> StoredSite | None:
    """The house no longer places this install: the position stays, and is a
    person's to change again."""
    pool = request.app.state.pool
    before = await _stored(pool)
    if before is None or before.source is None:
        return before
    site = StoredSite(lat=before.lat, lon=before.lon)
    await pool.execute(
        "UPDATE app_settings SET value = $2::jsonb, updated_at = now() WHERE key = $1",
        SITE_KEY,
        site.model_dump_json(),
    )
    await write_audit(
        pool,
        user=user,
        resource_type="settings",
        op="update",
        resource_id=None,
        payload={"site": site.model_dump()},
    )
    return site
