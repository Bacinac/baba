"""Turning a camera from the browser. Admin only, reads included: answering
what a camera can do means logging in to the device.

The three ways this can fail stay three answers. 404 is a camera that has no
motor this system can reach, which is permanent and is what hides the controls;
409 is a camera that turns but not like that; 502 is a camera that did not
answer, which says nothing about what it can do.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from baba_api.audit import write_audit
from baba_api.auth import AuthUser, current_user
from baba_api.camera_ptz import NoHome, NoPtz, Ptz, Unsupported

log = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    ptz = Ptz(app.state.pool, app.state.config.dsn)
    app.state.ptz = ptz
    try:
        await ptz.start()
    except Exception:
        log.exception("PTZ home keeper failed to start — cameras are not returned home")
    try:
        yield
    finally:
        await ptz.stop()


camera_ptz_router = APIRouter(lifespan=_lifespan)


class Move(BaseModel):
    move: Literal["left", "right", "up", "down", "zoom_in", "zoom_out"]


class Goto(BaseModel):
    preset: int = Field(ge=0, le=255)


class NewPreset(BaseModel):
    name: str = Field(min_length=1, max_length=31, pattern=r"\S")


class Tracking(BaseModel):
    on: bool


def _ptz(request: Request) -> Ptz:
    ptz = getattr(request.app.state, "ptz", None)
    if ptz is None:
        raise HTTPException(503, "PTZ is not running")
    return ptz


async def _do(action):
    try:
        # Shielded: a browser that goes away mid-return must not leave the
        # camera half-way with nobody clearing its away mark.
        return await asyncio.shield(asyncio.ensure_future(action))
    except LookupError as e:
        raise HTTPException(404, "camera not found") from e
    except NoPtz as e:
        raise HTTPException(404, "camera has no PTZ") from e
    except (Unsupported, NoHome) as e:
        raise HTTPException(409, str(e)) from e
    except Exception as e:
        text = str(e)
        reason = f"{type(e).__name__}: {text}" if text else type(e).__name__
        log.warning("PTZ: camera did not take the request: %s", reason)
        raise HTTPException(502, f"camera did not answer: {reason}") from e


@camera_ptz_router.get("/cameras/{camera_id}/ptz")
async def read_ptz(camera_id: UUID, request: Request) -> dict:
    return await _do(_ptz(request).state(camera_id))


@camera_ptz_router.post("/cameras/{camera_id}/ptz/move", status_code=204)
async def start_move(camera_id: UUID, body: Move, request: Request) -> None:
    await _do(_ptz(request).move(camera_id, body.move))


@camera_ptz_router.post("/cameras/{camera_id}/ptz/stop", status_code=204)
async def stop_move(camera_id: UUID, request: Request) -> None:
    await _do(_ptz(request).halt(camera_id))


@camera_ptz_router.post("/cameras/{camera_id}/ptz/goto", status_code=204)
async def goto_preset(camera_id: UUID, body: Goto, request: Request) -> None:
    await _do(_ptz(request).goto(camera_id, body.preset))


@camera_ptz_router.post("/cameras/{camera_id}/ptz/presets")
async def save_preset(
    camera_id: UUID,
    body: NewPreset,
    request: Request,
    user: AuthUser = Depends(current_user),
) -> dict:
    preset = await _do(_ptz(request).save_preset(camera_id, body.name.strip()))
    await write_audit(
        request.app.state.pool,
        user=user,
        resource_type="camera",
        op="update",
        resource_id=camera_id,
        payload={"ptz_preset": {"id": preset.id, "name": preset.name}},
    )
    return {"id": preset.id, "name": preset.name}


@camera_ptz_router.post("/cameras/{camera_id}/ptz/home")
async def save_home(
    camera_id: UUID, request: Request, user: AuthUser = Depends(current_user)
) -> dict:
    saved = await _do(_ptz(request).set_home(camera_id))
    await write_audit(
        request.app.state.pool,
        user=user,
        resource_type="camera",
        op="update",
        resource_id=camera_id,
        payload={"ptz_home": saved},
    )
    return saved


@camera_ptz_router.post("/cameras/{camera_id}/ptz/home/goto", status_code=204)
async def go_home(camera_id: UUID, request: Request) -> None:
    await _do(_ptz(request).go_home(camera_id))


@camera_ptz_router.put("/cameras/{camera_id}/ptz/tracking", status_code=204)
async def set_tracking(
    camera_id: UUID,
    body: Tracking,
    request: Request,
    user: AuthUser = Depends(current_user),
) -> None:
    await _do(_ptz(request).set_tracking(camera_id, body.on))
    await write_audit(
        request.app.state.pool,
        user=user,
        resource_type="camera",
        op="update",
        resource_id=camera_id,
        payload={"ptz_tracking": body.on},
    )
