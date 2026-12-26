"""Turning a camera, and knowing where it is meant to look.

A camera with a motor has ONE position its zones and regions were drawn for.
South left it on 04.12. — the camera restarted, ran its motor self-check and
came to rest facing a bush — and watched the bush for a week while every zone
on it described a view the lens no longer had. So moving a camera is half of
this module and the smaller half. The rest is home:

- home is a preset ON THE DEVICE, and the device's own guard position, so the
  camera goes back there 60 s after the last command with nobody's help;
- a move ordered from here is written down (`cameras.ptz_away_since`) BEFORE
  the motor turns, so the view check never judges a view that is away on
  purpose, and is cleared only once the camera is back and has stopped;
- a camera that comes back from an outage, and every camera when this process
  starts, is sent home — unless it is away on purpose.

Our own model and actions live in `Ptz`; what a vendor's API calls them lives
in an adapter (`ReolinkPtz`). Another maker is another adapter in `ADAPTERS`,
and nothing above it changes.

What the device can do is read off the device. No model names here: the same
product line ships with and without a zoom motor.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar, Protocol
from uuid import UUID

from baba_core.pg_listen import ResilientListener
from home_core.tasks import spawn

from baba_api.camera_ctl import CameraCreds, NotThisApi, _call, creds_for

log = logging.getLogger(__name__)

__all__ = [
    "ADAPTERS",
    "MOVES",
    "NoHome",
    "NoPtz",
    "Preset",
    "Ptz",
    "PtzAbility",
    "PtzAdapter",
    "ReolinkPtz",
    "Unsupported",
]

PAN_TILT = ("left", "right", "up", "down")
ZOOM = ("zoom_in", "zoom_out")
MOVES = PAN_TILT + ZOOM

# The name home carries on the device, where the vendor's app shows it too.
HOME_NAME = "BABA"

# A move runs until it is stopped. The stop is a second request from a browser
# that may have closed, lost its network or frozen in between, and a motor left
# running goes to its end stop. Every start is therefore stopped from here
# after this long, whoever else does or does not stop it.
_MOVE_LIMIT_S = 4.0

# The device's guard returns the camera this long after the last command, and
# takes no other value.
_GUARD_TIMEOUT_S = 60
# When we send our own return, behind the guard's. The guard is the device's
# promise and this is ours: a firmware that drops the guard, or a device that
# has none, still ends up home.
_RETURN_AFTER_S = _GUARD_TIMEOUT_S + 15.0

# How long a camera may take to arrive. The floor is there because the CX
# reports pan only: a pure tilt reads as "not moving" from the first poll.
_SETTLE_MIN_S = 5.0
_SETTLE_MAX_S = 30.0
_SELF_CHECK_MAX_S = 90.0

_ABILITY_TTL_S = 600.0


class NoPtz(RuntimeError):
    """This camera has no motor this system can reach. Permanent — not the
    same thing as a camera that is briefly away, and never answered like one."""


class Unsupported(ValueError):
    """The camera turns, but not like this (a zoom on a camera with no zoom
    motor)."""


class NoHome(ValueError):
    """Nobody has saved a home position for this camera yet."""


@dataclass(frozen=True)
class PtzAbility:
    pan_tilt: bool
    zoom: bool
    presets: bool
    tracking: bool


@dataclass(frozen=True)
class Preset:
    id: int
    name: str


class PtzAdapter(Protocol):
    """One maker's way of doing what `Ptz` asks for."""

    def __init__(self, creds: CameraCreds) -> None: ...
    async def ability(self) -> PtzAbility: ...
    async def presets(self) -> list[Preset]: ...
    async def free_preset_id(self) -> int: ...
    async def start(self, move: str) -> None: ...
    async def stop(self) -> None: ...
    async def goto(self, preset_id: int) -> None: ...
    async def save_preset(self, preset_id: int, name: str) -> None: ...
    async def guard_here(self) -> None: ...
    async def tracking(self) -> bool: ...
    async def set_tracking(self, on: bool) -> None: ...
    async def position(self) -> tuple | None: ...
    async def self_checking(self) -> bool: ...


class ReolinkPtz:
    """The vendor HTTP API (`/cgi-bin/api.cgi`), as read off an E1 Outdoor and
    two E1 Outdoor CX on 11.12."""

    _OPS: ClassVar[dict[str, str]] = {
        "left": "Left",
        "right": "Right",
        "up": "Up",
        "down": "Down",
        "zoom_in": "ZoomInc",
        "zoom_out": "ZoomDec",
    }

    def __init__(self, creds: CameraCreds) -> None:
        self._creds = creds

    async def _get(self, cmd: str, param: dict | None = None) -> dict:
        return await _call(
            self._creds,
            cmd,
            [{"cmd": cmd, "action": 0, "param": param or {"channel": 0}}],
        )

    async def _ctrl(self, op: str, **more: Any) -> None:
        await _call(
            self._creds,
            "PtzCtrl",
            [{"cmd": "PtzCtrl", "param": {"channel": 0, "op": op, **more}}],
        )

    async def ability(self) -> PtzAbility:
        value = await _call(
            self._creds,
            "GetAbility",
            [{"cmd": "GetAbility", "param": {"User": {"userName": self._creds.user}}}],
        )
        chans = (value.get("Ability") or {}).get("abilityChn") or [{}]

        def ver(key: str) -> int:
            return int((chans[0].get(key) or {}).get("ver") or 0)

        turns = ver("ptzCtrl") > 0
        ability = PtzAbility(
            pan_tilt=turns and ver("ptzDirection") > 0,
            # `ptzType` 1 and 2 are the zoom-only and full PTZ lines, which
            # predate the `supportZoom` flag.
            zoom=turns and (ver("supportZoom") > 0 or ver("ptzType") in (1, 2)),
            presets=ver("ptzPreset") > 0,
            tracking=ver("aiTrack") > 0,
        )
        if not (ability.pan_tilt or ability.zoom):
            raise NoPtz(f"{self._creds.host} has no motor")
        return ability

    async def _slots(self) -> list[dict]:
        slots = (await self._get("GetPtzPreset")).get("PtzPreset")
        if not isinstance(slots, list):
            raise RuntimeError("GetPtzPreset: no presets in answer")
        return slots

    async def presets(self) -> list[Preset]:
        return [
            Preset(int(s["id"]), str(s.get("name") or ""))
            for s in await self._slots()
            if s.get("enable")
        ]

    async def free_preset_id(self) -> int:
        # The device lists every slot it has, used or not, and numbers them
        # itself — from 0 on the cameras here, from 1 in the vendor's paper.
        for slot in await self._slots():
            if not slot.get("enable"):
                return int(slot["id"])
        raise RuntimeError("every preset slot on the camera is taken")

    async def start(self, move: str) -> None:
        await self._ctrl(self._OPS[move])

    async def stop(self) -> None:
        await self._ctrl("Stop")

    async def goto(self, preset_id: int) -> None:
        await self._ctrl("ToPos", id=int(preset_id))

    async def save_preset(self, preset_id: int, name: str) -> None:
        await _call(
            self._creds,
            "SetPtzPreset",
            [
                {
                    "cmd": "SetPtzPreset",
                    "action": 0,
                    "param": {
                        "PtzPreset": {
                            "channel": 0,
                            "enable": 1,
                            "id": int(preset_id),
                            "name": name,
                        }
                    },
                }
            ],
        )

    async def guard_here(self) -> None:
        await _call(
            self._creds,
            "SetPtzGuard",
            [
                {
                    "cmd": "SetPtzGuard",
                    "action": 0,
                    "param": {
                        "PtzGuard": {
                            "channel": 0,
                            "cmdStr": "setPos",
                            "bSaveCurrentPos": 1,
                            "benable": 1,
                            "bexistPos": 1,
                            "timeout": _GUARD_TIMEOUT_S,
                        }
                    },
                }
            ],
        )
        # Read back: all three cameras here already answered `bexistPos` 1 with
        # `benable` 0, a guard position that guards nothing.
        guard = (await self._get("GetPtzGuard")).get("PtzGuard") or {}
        if not guard.get("benable"):
            raise RuntimeError("SetPtzGuard: the camera did not arm its guard")

    async def tracking(self) -> bool:
        value = await self._get("GetAiCfg")
        if "aiTrack" not in value:
            raise RuntimeError("GetAiCfg: no tracking in answer")
        return bool(value["aiTrack"])

    async def set_tracking(self, on: bool) -> None:
        await _call(
            self._creds,
            "SetAiCfg",
            [{"cmd": "SetAiCfg", "action": 0, "param": {"channel": 0, "aiTrack": 1 if on else 0}}],
        )
        if await self.tracking() != on:
            raise RuntimeError("SetAiCfg: the camera kept its tracking as it was")

    async def position(self) -> tuple | None:
        try:
            value = await self._get("GetPtzCurPos", {"PtzCurPos": {"channel": 0}})
        except RuntimeError:
            return None
        pos = value.get("PtzCurPos") or {}
        return tuple(pos.get(k) for k in ("Ppos", "Tpos", "Zpos"))

    async def self_checking(self) -> bool:
        try:
            return (await self._get("GetPtzCheckState")).get("PtzCheckState") == 1
        except RuntimeError:
            return False


ADAPTERS: tuple[type[PtzAdapter], ...] = (ReolinkPtz,)


@dataclass(frozen=True)
class _Camera:
    id: UUID
    slug: str
    creds: CameraCreds
    home_preset: int | None
    away_since: datetime | None


class Ptz:
    """The one thing that turns cameras. Lives in the api for the reason
    `camera_ctl` does: two writers to one device is a state nobody can explain."""

    def __init__(self, pool: Any, dsn: str | None = None) -> None:
        self._pool = pool
        self._dsn = dsn
        self._listener: ResilientListener | None = None
        self._abilities: dict[str, tuple[type[PtzAdapter], PtzAbility, float]] = {}
        # Bumped by every command. A return that finds it changed since its own
        # `goto` knows somebody moved the camera again while it was arriving,
        # and must not call that position home.
        self._gen: defaultdict[UUID, int] = defaultdict(int)
        self._stops: dict[UUID, asyncio.Task] = {}
        self._returns: dict[UUID, asyncio.Task] = {}
        self._errands: set[asyncio.Task] = set()

    # ---- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        """Send home every camera that has one, and listen for cameras coming
        back. The motor self-check after a camera's restart is what moved south,
        and a restart of ours may have slept through one."""
        rows = await self._pool.fetch(
            "SELECT id, ptz_away_since FROM cameras WHERE enabled AND ptz_home_preset IS NOT NULL"
        )
        for r in rows:
            if r["ptz_away_since"] is None:
                self._errand(self._send_home(r["id"], "this process started"))
            else:
                self._schedule_return(r["id"])
        if self._dsn:
            self._listener = ResilientListener(
                self._dsn, ["events_new"], self._on_event, name="ptz-camera-online"
            )
            await self._listener.start()

    async def stop(self) -> None:
        if self._listener is not None:
            await self._listener.stop()
        tasks = [*self._stops.values(), *self._returns.values(), *self._errands]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def _errand(self, coro) -> None:
        task = spawn(coro, name="ptz-errand", log=log)
        self._errands.add(task)
        task.add_done_callback(self._errands.discard)

    def _on_event(self, _channel: str, payload: str) -> None:
        try:
            event = json.loads(payload)
        except ValueError:
            return
        if event.get("kind") == "camera_online" and event.get("camera_id"):
            self._errand(self._send_home(UUID(event["camera_id"]), "it came back online"))

    async def _send_home(self, camera_id: UUID, why: str) -> None:
        """Home, for a camera nobody asked to be anywhere else. Never raises:
        nothing is waiting for the answer, so the log is where it has to go."""
        try:
            cam = await self._camera(camera_id)
            if cam.home_preset is None or cam.away_since is not None:
                return
            await self.go_home(camera_id, after_self_check=True)
            log.info("camera %s sent home: %s", cam.slug, why)
        except (NoPtz, NoHome, LookupError) as e:
            log.info("camera %s not sent home (%s): %s", camera_id, why, e)
        except Exception:
            log.exception("camera %s could not be sent home (%s)", camera_id, why)

    # ---- device ----------------------------------------------------------

    async def _camera(self, camera_id: UUID) -> _Camera:
        row = await self._pool.fetchrow(
            "SELECT slug, stream_url, ptz_home_preset, ptz_away_since "
            "FROM cameras WHERE id = $1 AND enabled",
            camera_id,
        )
        if row is None:
            raise LookupError("camera not found")
        creds = creds_for(row["stream_url"])
        if creds is None:
            raise NoPtz("camera has no reachable address or login in its stream")
        return _Camera(camera_id, row["slug"], creds, row["ptz_home_preset"], row["ptz_away_since"])

    async def _open(self, cam: _Camera) -> tuple[PtzAdapter, PtzAbility]:
        known = self._abilities.get(cam.creds.host)
        if known and time.monotonic() - known[2] < _ABILITY_TTL_S:
            return known[0](cam.creds), known[1]
        for kind in ADAPTERS:
            adapter = kind(cam.creds)
            try:
                ability = await adapter.ability()
            except NotThisApi:
                continue
            self._abilities[cam.creds.host] = (kind, ability, time.monotonic())
            return adapter, ability
        raise NoPtz(f"camera {cam.slug} speaks no API this system can turn it by")

    # ---- away and home ---------------------------------------------------

    async def _leave_home(self, cam: _Camera, order) -> None:
        """Give an order that takes the camera off home. Away is written first:
        written after, the view check gets a moved view and no reason for it."""
        self._gen[cam.id] += 1
        marked = await self._pool.fetchval(
            "UPDATE cameras SET ptz_away_since = now() "
            "WHERE id = $1 AND ptz_away_since IS NULL RETURNING true",
            cam.id,
        )
        try:
            await order()
        except BaseException:
            if marked:
                await self._arrived(cam.id)
            raise
        if cam.home_preset is not None:
            self._schedule_return(cam.id)

    async def _arrived(self, camera_id: UUID) -> None:
        await self._pool.execute(
            "UPDATE cameras SET ptz_away_since = NULL WHERE id = $1 AND ptz_away_since IS NOT NULL",
            camera_id,
        )

    def _cancel(self, tasks: dict[UUID, asyncio.Task], camera_id: UUID) -> None:
        task = tasks.pop(camera_id, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _schedule_return(self, camera_id: UUID) -> None:
        self._cancel(self._returns, camera_id)

        async def _return() -> None:
            while True:
                await asyncio.sleep(_RETURN_AFTER_S)
                try:
                    await self.go_home(camera_id)
                    return
                except (NoHome, NoPtz, LookupError) as e:
                    log.warning("camera %s is away and cannot be returned: %s", camera_id, e)
                    return
                except Exception:
                    # Left away, and tried again: a camera we could not bring
                    # back must not read as one that is home.
                    log.exception("camera %s did not return home — will retry", camera_id)

        self._returns[camera_id] = spawn(_return(), name="ptz-return", log=log)

    async def _settle(self, adapter: PtzAdapter) -> None:
        started = time.monotonic()
        await asyncio.sleep(_SETTLE_MIN_S)
        last = await adapter.position()
        while last is not None and time.monotonic() - started < _SETTLE_MAX_S:
            await asyncio.sleep(1.0)
            now = await adapter.position()
            if now == last:
                return
            last = now

    async def go_home(self, camera_id: UUID, *, after_self_check: bool = False) -> None:
        cam = await self._camera(camera_id)
        if cam.home_preset is None:
            raise NoHome("camera has no home position")
        adapter, _ability = await self._open(cam)
        self._cancel(self._returns, camera_id)
        self._cancel(self._stops, camera_id)
        self._gen[camera_id] += 1
        gen = self._gen[camera_id]
        if after_self_check:
            # A camera that has just restarted is still turning its motor end
            # to end, and drops an order given meanwhile.
            for _ in range(int(_SELF_CHECK_MAX_S / 2)):
                if not await adapter.self_checking():
                    break
                await asyncio.sleep(2.0)
        await adapter.goto(cam.home_preset)
        await self._settle(adapter)
        # Only once it has stopped: cleared on the way, the view check compares
        # a view that is still sweeping the yard.
        if self._gen[camera_id] == gen:
            await self._arrived(camera_id)

    async def set_home(self, camera_id: UUID) -> dict:
        """Where the camera looks now is home: a preset and the guard position
        on the device, and from this moment the position the zones are for."""
        cam = await self._camera(camera_id)
        adapter, ability = await self._open(cam)
        if not ability.presets:
            raise Unsupported("camera keeps no presets")
        self._cancel(self._stops, camera_id)
        preset_id = cam.home_preset
        if preset_id is None or preset_id not in {p.id for p in await adapter.presets()}:
            preset_id = await adapter.free_preset_id()
        await adapter.save_preset(preset_id, HOME_NAME)
        guarded = True
        try:
            await adapter.guard_here()
        except RuntimeError as e:
            # Home still holds — we return the camera ourselves — and the
            # caller is told the device will not do it on its own.
            guarded = False
            log.warning("camera %s keeps home without a guard: %s", cam.slug, e)
        self._cancel(self._returns, camera_id)
        self._gen[camera_id] += 1
        await self._pool.execute(
            "UPDATE cameras SET ptz_home_preset = $2, ptz_home_set_at = now(), "
            "ptz_away_since = NULL WHERE id = $1",
            camera_id,
            preset_id,
        )
        log.info("camera %s home saved as preset %d (guard %s)", cam.slug, preset_id, guarded)
        return {"preset": preset_id, "guard": guarded}

    # ---- commands --------------------------------------------------------

    async def state(self, camera_id: UUID) -> dict:
        """What this camera can do and where it stands, read off the device."""
        cam = await self._camera(camera_id)
        adapter, ability = await self._open(cam)
        presets = await adapter.presets() if ability.presets else []
        return {
            "pan_tilt": ability.pan_tilt,
            "zoom": ability.zoom,
            "can_preset": ability.presets,
            "presets": [
                {"id": p.id, "name": p.name, "home": p.id == cam.home_preset} for p in presets
            ],
            # A home whose preset was deleted in the vendor's app is no home.
            "home": cam.home_preset is not None and cam.home_preset in {p.id for p in presets},
            "away_since": cam.away_since.isoformat() if cam.away_since else None,
            "tracking": await adapter.tracking() if ability.tracking else None,
        }

    async def move(self, camera_id: UUID, move: str) -> None:
        if move not in MOVES:
            raise Unsupported(f"unknown move {move!r}")
        cam = await self._camera(camera_id)
        adapter, ability = await self._open(cam)
        if not (ability.zoom if move in ZOOM else ability.pan_tilt):
            raise Unsupported(f"camera cannot {move}")
        self._cancel(self._stops, camera_id)
        await self._leave_home(cam, lambda: adapter.start(move))

        async def _limit() -> None:
            await asyncio.sleep(_MOVE_LIMIT_S)
            try:
                await adapter.stop()
            except Exception:
                log.exception("camera %s: a move ran out and could not be stopped", cam.slug)

        self._stops[camera_id] = spawn(_limit(), name="ptz-move-limit", log=log)

    async def halt(self, camera_id: UUID) -> None:
        cam = await self._camera(camera_id)
        adapter, _ability = await self._open(cam)
        self._cancel(self._stops, camera_id)
        await adapter.stop()

    async def goto(self, camera_id: UUID, preset_id: int) -> None:
        cam = await self._camera(camera_id)
        if preset_id == cam.home_preset:
            await self.go_home(camera_id)
            return
        adapter, ability = await self._open(cam)
        if not ability.presets:
            raise Unsupported("camera keeps no presets")
        self._cancel(self._stops, camera_id)
        await self._leave_home(cam, lambda: adapter.goto(preset_id))

    async def save_preset(self, camera_id: UUID, name: str) -> Preset:
        cam = await self._camera(camera_id)
        adapter, ability = await self._open(cam)
        if not ability.presets:
            raise Unsupported("camera keeps no presets")
        preset = Preset(await adapter.free_preset_id(), name)
        await adapter.save_preset(preset.id, preset.name)
        return preset

    async def set_tracking(self, camera_id: UUID, on: bool) -> None:
        cam = await self._camera(camera_id)
        adapter, ability = await self._open(cam)
        if not ability.tracking:
            raise Unsupported("camera has no tracking of its own")
        await adapter.set_tracking(on)
        log.info("camera %s own tracking %s", cam.slug, "on" if on else "off")
