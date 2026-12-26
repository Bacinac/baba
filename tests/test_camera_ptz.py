"""A camera that turns has one position its zones are for.

South sat facing a bush for a week after its own restart. What is pinned here
is everything that keeps that from being silent: a move we order is written
down before the motor turns, home is cleared only once the camera has arrived
and stopped, and a camera that comes back from an outage is sent home unless
somebody moved it on purpose.
"""

import asyncio
import json
from datetime import UTC, datetime
from typing import ClassVar
from uuid import UUID

import baba_api.camera_ptz as mod
import pytest
from baba_api.camera_ctl import NotThisApi, creds_for
from baba_api.camera_ptz import NoHome, NoPtz, Preset, Ptz, PtzAbility, ReolinkPtz, Unsupported

CAM = UUID(int=18)
CREDS = creds_for("rtsp://admin:secret@192.168.10.18:554/Preview_01_main")

# abilityChn[0] as the devices answered it on 11.12., cut to what is read.
SOUTH = {
    "ptzCtrl": {"ver": 2},
    "ptzDirection": {"ver": 1},
    "ptzPreset": {"ver": 1},
    "ptzType": {"ver": 5},
    "supportZoom": {"ver": 1},
    "aiTrack": {"ver": 1},
}
BACKYARD = {
    "ptzCtrl": {"ver": 1},
    "ptzDirection": {"ver": 1},
    "ptzPreset": {"ver": 1},
    "ptzType": {"ver": 3},
    "supportZoom": {"ver": 0},
    "aiTrack": {"ver": 1},
}
SHED = {
    "ptzCtrl": {"ver": 0},
    "ptzDirection": {"ver": 0},
    "ptzPreset": {"ver": 0},
    "ptzType": {"ver": 0},
    "supportZoom": {"ver": 0},
    "aiTrack": {"ver": 0},
}


class Pool:
    """One camera row, and every write to it in order."""

    def __init__(self, home=None, away=None):
        self.home, self.away, self.home_set = home, away, False
        self.log = []

    async def fetchrow(self, _sql, *_args):
        return {
            "slug": "south",
            "stream_url": "rtsp://admin:secret@192.168.10.18:554/x",
            "ptz_home_preset": self.home,
            "ptz_away_since": self.away,
        }

    async def fetch(self, _sql, *_args):
        return [{"id": CAM, "ptz_away_since": self.away}] if self.home is not None else []

    async def fetchval(self, sql, *_args):
        assert "ptz_away_since = now()" in sql and "ptz_away_since IS NULL" in sql
        if self.away is not None:
            return None
        self.away = datetime.now(UTC)
        self.log.append("away")
        return True

    async def execute(self, sql, *args):
        if "ptz_home_set_at = now()" in sql:
            assert "ptz_away_since = NULL" in sql
            self.home, self.away, self.home_set = args[1], None, True
            self.log.append("home_saved")
        else:
            assert "ptz_away_since = NULL" in sql
            if self.away is not None:
                self.away = None
                self.log.append("arrived")


class Device:
    """A camera as `Ptz` sees one. Shares the pool's log, so the order of
    'written down' and 'the motor turned' can be read off one list."""

    ability_ = PtzAbility(pan_tilt=True, zoom=True, presets=True, tracking=True)
    slots: ClassVar[dict] = {0: "Parking", 1: "Door"}
    refuse = None  # the next order raises this
    guard_refused = False
    checking = 0  # self-check polls left
    log: ClassVar[list] = []

    def __init__(self, _creds):
        pass

    async def ability(self):
        return self.ability_

    async def presets(self):
        return [Preset(i, n) for i, n in sorted(Device.slots.items())]

    async def free_preset_id(self):
        return next(i for i in range(64) if i not in Device.slots)

    async def _order(self, what):
        if Device.refuse is not None:
            raise Device.refuse
        Device.log.append(what)

    async def start(self, move):
        await self._order(f"start:{move}")

    async def stop(self):
        await self._order("stop")

    async def goto(self, preset_id):
        await self._order(f"goto:{preset_id}")

    async def save_preset(self, preset_id, name):
        await self._order(f"preset:{preset_id}:{name}")
        Device.slots[preset_id] = name

    async def guard_here(self):
        if Device.guard_refused:
            raise RuntimeError("SetPtzGuard: not supported")
        await self._order("guard")

    async def tracking(self):
        return True

    async def set_tracking(self, on):
        await self._order(f"tracking:{on}")

    async def position(self):
        return (1424, 229, 160)

    async def self_checking(self):
        Device.checking -= 1
        return Device.checking >= 0


@pytest.fixture(autouse=True)
def _device(monkeypatch):
    monkeypatch.setattr(mod, "ADAPTERS", (Device,))
    monkeypatch.setattr(mod, "_SETTLE_MIN_S", 0.02)
    monkeypatch.setattr(mod, "_MOVE_LIMIT_S", 0.05)
    monkeypatch.setattr(mod, "_RETURN_AFTER_S", 0.1)
    Device.ability_ = PtzAbility(pan_tilt=True, zoom=True, presets=True, tracking=True)
    Device.slots = {0: "Parking", 1: "Door"}
    Device.refuse, Device.guard_refused, Device.checking = None, False, 0
    Device.log = []

    real_sleep = asyncio.sleep

    async def _fast(seconds):
        await real_sleep(seconds if seconds < 1 else 0.01)

    monkeypatch.setattr(mod.asyncio, "sleep", _fast)


def _ptz(pool) -> Ptz:
    pool.log = Device.log
    return Ptz(pool)


def _run(body):
    async def main():
        ptz = None
        try:
            ptz = await body()
        finally:
            if isinstance(ptz, Ptz):
                await ptz.stop()

    asyncio.run(main())


def _ability(chan: dict) -> PtzAbility:
    adapter = ReolinkPtz(CREDS)

    async def _answer(_creds, cmd, _body):
        assert cmd == "GetAbility"
        return {"Ability": {"abilityChn": [chan]}}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mod, "_call", _answer)
        return asyncio.run(adapter.ability())


def test_what_a_camera_can_do_is_read_off_the_camera():
    assert _ability(SOUTH) == PtzAbility(pan_tilt=True, zoom=True, presets=True, tracking=True)
    # Same product line, no zoom motor.
    assert _ability(BACKYARD) == PtzAbility(pan_tilt=True, zoom=False, presets=True, tracking=True)
    with pytest.raises(NoPtz):
        _ability(SHED)


def test_a_camera_that_speaks_another_api_has_no_ptz_rather_than_an_outage(monkeypatch):
    class Hikvision(Device):
        async def ability(self):
            raise NotThisApi("GetAbility: this camera has no /cgi-bin/api.cgi")

    monkeypatch.setattr(mod, "ADAPTERS", (Hikvision,))

    async def body():
        ptz = _ptz(Pool())
        with pytest.raises(NoPtz):
            await ptz.state(CAM)
        return ptz

    _run(body)


def test_away_is_written_down_before_the_motor_turns():
    async def body():
        pool = Pool()
        ptz = _ptz(pool)
        await ptz.move(CAM, "left")
        assert pool.log[:2] == ["away", "start:left"]
        first = pool.away
        await ptz.move(CAM, "up")
        assert pool.away == first, "away dates from the move that LEFT home"
        return ptz

    _run(body)


def test_a_move_the_camera_refused_leaves_it_home():
    async def body():
        pool = Pool()
        ptz = _ptz(pool)
        Device.refuse = RuntimeError("PtzCtrl: rcv failed")
        with pytest.raises(RuntimeError):
            await ptz.move(CAM, "left")
        assert pool.away is None
        return ptz

    _run(body)


def test_a_camera_without_a_zoom_motor_is_not_asked_to_zoom():
    Device.ability_ = PtzAbility(pan_tilt=True, zoom=False, presets=True, tracking=True)

    async def body():
        pool = Pool()
        ptz = _ptz(pool)
        with pytest.raises(Unsupported):
            await ptz.move(CAM, "zoom_in")
        assert pool.log == [] and pool.away is None
        return ptz

    _run(body)


def test_a_move_nobody_stopped_is_stopped_from_here():
    async def body():
        ptz = _ptz(Pool())
        await ptz.move(CAM, "right")
        await asyncio.sleep(0.15)
        assert "stop" in Device.log
        return ptz

    _run(body)


def test_home_is_a_preset_and_the_guard_on_the_device():
    async def body():
        pool = Pool(away=datetime.now(UTC))
        ptz = _ptz(pool)
        saved = await ptz.set_home(CAM)
        assert saved == {"preset": 2, "guard": True}
        assert pool.log == ["preset:2:BABA", "guard", "home_saved"]
        assert pool.home == 2 and pool.home_set and pool.away is None
        # Saved again from somewhere else: the same slot, not a second home.
        await ptz.set_home(CAM)
        assert pool.log[3] == "preset:2:BABA"
        return ptz

    _run(body)


def test_a_camera_with_no_guard_still_has_a_home_and_says_so():
    Device.guard_refused = True

    async def body():
        pool = Pool()
        ptz = _ptz(pool)
        assert await ptz.set_home(CAM) == {"preset": 2, "guard": False}
        assert pool.home == 2
        return ptz

    _run(body)


def test_going_home_clears_away_only_once_the_camera_has_arrived():
    async def body():
        pool = Pool(home=2, away=datetime.now(UTC))
        ptz = _ptz(pool)
        await ptz.go_home(CAM)
        assert pool.log == ["goto:2", "arrived"] and pool.away is None
        return ptz

    _run(body)


def test_a_move_given_while_the_camera_returns_keeps_it_away():
    async def body():
        pool = Pool(home=2, away=datetime.now(UTC))
        ptz = _ptz(pool)
        returning = asyncio.ensure_future(ptz.go_home(CAM))
        await asyncio.sleep(0.005)
        await ptz.move(CAM, "left")
        await returning
        assert pool.away is not None
        assert "arrived" not in pool.log[: pool.log.index("start:left") + 1]
        return ptz

    _run(body)


def test_going_to_the_home_preset_is_going_home():
    async def body():
        pool = Pool(home=2, away=datetime.now(UTC))
        ptz = _ptz(pool)
        await ptz.goto(CAM, 2)
        assert pool.away is None
        await ptz.goto(CAM, 0)
        assert pool.away is not None and pool.log[-2:] == ["away", "goto:0"]
        return ptz

    _run(body)


def test_a_camera_left_away_is_brought_back_after_the_guard_time():
    async def body():
        pool = Pool(home=2)
        ptz = _ptz(pool)
        await ptz.move(CAM, "left")
        await ptz.halt(CAM)
        await asyncio.sleep(0.4)
        assert pool.log[-2:] == ["goto:2", "arrived"] and pool.away is None
        return ptz

    _run(body)


def test_without_a_home_there_is_nowhere_to_return_to():
    async def body():
        pool = Pool()
        ptz = _ptz(pool)
        with pytest.raises(NoHome):
            await ptz.go_home(CAM)
        await ptz.move(CAM, "left")
        await asyncio.sleep(0.3)
        assert pool.away is not None, "away stands until a home is saved"
        return ptz

    _run(body)


def test_a_camera_back_from_an_outage_is_sent_home_after_its_self_check():
    async def body():
        pool = Pool(home=2)
        ptz = _ptz(pool)
        Device.checking = 2
        ptz._on_event("events_new", json.dumps({"kind": "camera_online", "camera_id": str(CAM)}))
        await asyncio.sleep(0.5)
        assert Device.log == ["goto:2"] and Device.checking < 0
        return ptz

    _run(body)


def test_a_camera_moved_on_purpose_is_not_sent_home_by_an_outage():
    async def body():
        pool = Pool(home=2, away=datetime.now(UTC))
        ptz = _ptz(pool)
        ptz._on_event("events_new", json.dumps({"kind": "camera_online", "camera_id": str(CAM)}))
        ptz._on_event("events_new", json.dumps({"kind": "person_entered", "camera_id": str(CAM)}))
        await asyncio.sleep(0.05)
        assert Device.log == []
        return ptz

    _run(body)


def test_every_camera_with_a_home_is_sent_there_when_this_process_starts():
    async def body():
        pool = Pool(home=2)
        ptz = _ptz(pool)
        await ptz.start()
        await asyncio.sleep(0.3)
        assert Device.log == ["goto:2"]
        return ptz

    _run(body)


def test_the_state_names_home_only_while_its_preset_exists():
    async def body():
        pool = Pool(home=1)
        ptz = _ptz(pool)
        state = await ptz.state(CAM)
        assert state["home"] is True and state["tracking"] is True
        assert state["presets"] == [
            {"id": 0, "name": "Parking", "home": False},
            {"id": 1, "name": "Door", "home": True},
        ]
        del Device.slots[1]  # deleted in the vendor's app
        assert (await ptz.state(CAM))["home"] is False
        return ptz

    _run(body)
