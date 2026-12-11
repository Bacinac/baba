"""Where the installation is.

One consumer so far: a floodlight's device timer is the night at the site,
sunset to sunrise (`camera_ctl.lamp_rail`). The position is the operator's to
enter, so it lives in `app_settings` and is set from Settings → System.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from baba_api.audit import write_audit
from baba_api.auth import AuthUser, current_user
from baba_api.camera_ctl import SITE_KEY, site_of

site_router = APIRouter(tags=["system"])


class Site(BaseModel):
    # Degrees, north and east positive.
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


@site_router.get("/system/site", response_model=Site | None)
async def get_site(request: Request) -> Site | None:
    site = await site_of(request.app.state.pool)
    return Site(lat=site[0], lon=site[1]) if site else None


@site_router.put("/system/site", response_model=Site)
async def put_site(
    payload: Site, request: Request, user: AuthUser = Depends(current_user)
) -> Site:
    pool = request.app.state.pool
    await pool.execute(
        """
        INSERT INTO app_settings (key, value) VALUES ($1, $2::jsonb)
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
        """,
        SITE_KEY,
        json.dumps(payload.model_dump()),
    )
    await write_audit(
        pool,
        user=user,
        resource_type="settings",
        op="update",
        resource_id=None,
        payload={"site": payload.model_dump()},
    )
    # The armed lamps get the new night now, not at the keeper's next round.
    request.app.state.lamp_rails_wake.set()
    return payload
