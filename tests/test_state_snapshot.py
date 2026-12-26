"""What travels on the per-camera state plane, and what deliberately does not.

DIDA arms the yard light off BABA's verdict about darkness rather than its own
weather station, because the station cannot see the range that matters: its
first non-zero reading is 0.08 W/m2 — a single rung, 10 lux — and west has a
colour picture again about six minutes before that. A pyranometer built for a
quarter of a million lux quantises above the point where dusk is decided.
"""

import asyncio
import json
from datetime import UTC, datetime

from baba_event_manager.state_snapshot import StateSnapshotPublisher


class Nats:
    def __init__(self):
        self.sent = []

    async def publish(self, subject, payload):
        self.sent.append((subject, json.loads(payload)))


def test_the_illumination_band_travels_but_the_number_behind_it_does_not():
    """The band carries all of the hysteresis already — sticky colour bands
    plus the debounce on consecutive buckets — which is exactly what a mirror
    must not re-derive. `luma_avg` stays behind: it moves every minute on a
    still scene, and a snapshot that publishes on change would turn every quiet
    camera into a once-a-minute talker saying nothing."""
    nc = Nats()
    pub = StateSnapshotPublisher(nc)
    asyncio.run(pub.update_light("cam-uuid", "West", "dark"))
    asyncio.run(pub.update_light("cam-uuid", "West", "dark"))
    assert len(nc.sent) == 1, "a band that did not change stays off the bus"
    subject, body = nc.sent[0]
    assert subject == "baba.state.cam-uuid"
    assert body["light_condition"] == "dark"
    assert "luma_avg" not in body

    asyncio.run(pub.update_light("cam-uuid", "West", "normal"))
    assert nc.sent[-1][1]["light_condition"] == "normal"
    # A camera whose band we no longer know must not keep asserting the last
    # one: the field goes, and the consumer stops mirroring it.
    asyncio.run(pub.update_light("cam-uuid", "West", None))
    assert "light_condition" not in nc.sent[-1][1]


def test_a_band_measured_on_a_picture_we_changed_is_not_the_yards_band():
    """The headlight swap holds west monochrome for 45 seconds. Straddling two
    telemetry buckets that reads as two consecutive `ir` samples — enough to
    clear the debounce, switch the setpoint profile, and now enough to arm a
    lamp — on nothing that happened outside the camera."""
    from baba_event_manager.telemetry import LIGHT_DEBOUNCE_BUCKETS, TelemetrySink

    class Pool:
        def __init__(self, held):
            self.held = held
            self.switched = []

        async def fetchval(self, sql, *args):
            if "camera_profile_override" in sql:
                return 1 if self.held else None
            return "normal"

    async def _run(held):
        pool = Pool(held)
        sink = TelemetrySink(pool)
        switched = []

        async def _switch(slug, new):
            switched.append((slug, new))

        sink._switch_light = _switch
        for _ in range(LIGHT_DEBOUNCE_BUCKETS):
            await sink._track_light("west", {"luma_avg": 20.0, "ir_ratio": 1.0})
        return switched

    assert asyncio.run(_run(held=False)), "an honest dark reading still switches"
    assert asyncio.run(_run(held=True)) == [], "one taken while we hold the camera does not"


class Clock:
    def __init__(self):
        self.ns = 1_765_000_000 * 1_000_000_000

    def __call__(self):
        return self.ns

    def advance(self, s):
        self.ns += int(s * 1e9)


class Track:
    def __init__(self, class_id=0, motion_state="active"):
        self.class_id = class_id
        self.motion_state = motion_state


def _frame(pub, tracks=(), zones=None):
    return asyncio.run(
        pub.update_vision(
            "west-uuid",
            "West",
            list(tracks),
            zones or {"p1-uuid": True},
            0,
            {"ivo-uuid": "Ivo"},
            {"ivo-uuid": "face"},
            {"ivo-uuid": "2026-12-09T07:00:00+00:00"},
            lens_obstructed=True,
        )
    )


def test_a_dead_camera_stops_looking_alive():
    """West went dark on the morning of 9.12. and kept publishing that
    morning's `light_condition: normal` — and, without a restart, its occupied
    zone — through the night. Silence past OFFLINE_AFTER_S says `online:
    false`, empties every vision field (zones keep their keys, read false) and
    drops the band read off a picture we no longer get."""
    from baba_event_manager.state_snapshot import OFFLINE_AFTER_S, Liveness

    nc, clock = Nats(), Clock()
    pub = StateSnapshotPublisher(nc, clock=clock)
    asyncio.run(pub.update_light("west-uuid", "West", "normal"))
    back = _frame(pub, [Track()])
    assert back == Liveness("west-uuid", True, clock.ns)
    body = nc.sent[-1][1]
    assert (body["online"], body["light_condition"], body["zones"]) == (
        True,
        "normal",
        {"p1-uuid": True},
    )
    last_frame = clock.ns

    clock.advance(OFFLINE_AFTER_S - 1)
    assert asyncio.run(pub.sweep({"west-uuid": "West"})) == [], (
        "a quiet minute is not a dead camera"
    )
    clock.advance(1)
    assert asyncio.run(pub.sweep({"west-uuid": "West"})) == [
        Liveness("west-uuid", False, last_frame)
    ]
    body = nc.sent[-1][1]
    assert body["online"] is False
    assert body["since"] == datetime.fromtimestamp(last_frame / 1e9, tz=UTC).isoformat()
    assert "light_condition" not in body
    assert body["zones"] == {"p1-uuid": False}
    assert (body["motion"], body["person_count"], body["object_class"]) == (False, 0, "none")
    assert body["identities"] == body["identity_sources"] == body["identity_since"] == {}
    assert body["lens_obstructed"] is False

    # Said once: the next sweep and a band change while dark stay off the bus.
    sent = len(nc.sent)
    assert asyncio.run(pub.sweep({"west-uuid": "West"})) == []
    asyncio.run(pub.update_light("west-uuid", "West", "ir"))
    assert len(nc.sent) == sent
    asyncio.run(pub.republish_all())
    assert "light_condition" not in nc.sent[-1][1], "the heartbeat repeats the dark body"

    clock.advance(30)
    assert _frame(pub) == Liveness("west-uuid", True, clock.ns)
    body = nc.sent[-1][1]
    assert (body["online"], body["light_condition"]) == (True, "ir")


def test_a_restart_keeps_a_dark_camera_dark_from_its_real_silence():
    """The last `camera_offline` in Activity is the state across a restart; a
    camera that went dark while we were down is timed from the ingestor's last
    minute with frames out, not from our start; one never heard from at all is
    timed from our start and cannot say since when."""
    from baba_event_manager.state_snapshot import OFFLINE_AFTER_S

    nc, clock = Nats(), Clock()
    pub = StateSnapshotPublisher(nc, clock=clock)
    dark = datetime(2026, 12, 9, 6, 33, 51, tzinfo=UTC)
    pub.seed("west-uuid", "West", offline_since=dark, last_frame=dark)
    pub.seed(
        "gate-uuid",
        "Gate",
        offline_since=None,
        last_frame=datetime.fromtimestamp(clock.ns / 1e9 - OFFLINE_AFTER_S, tz=UTC),
    )
    pub.seed("door-uuid", "Door", offline_since=None, last_frame=None)
    asyncio.run(pub.update_light("west-uuid", "West", "normal"))
    west = nc.sent[-1][1]
    assert (west["online"], west["since"]) == (False, dark.isoformat())
    assert "light_condition" not in west

    gone = asyncio.run(pub.sweep({"west-uuid": "West", "gate-uuid": "Gate", "door-uuid": "Door"}))
    assert [(g.camera_id, g.since_ns) for g in gone] == [
        ("gate-uuid", clock.ns - OFFLINE_AFTER_S * 1_000_000_000)
    ], "west is already dark; door is still inside its grace"
    clock.advance(OFFLINE_AFTER_S)
    gone = asyncio.run(pub.sweep({"west-uuid": "West", "gate-uuid": "Gate", "door-uuid": "Door"}))
    assert [(g.camera_id, g.since_ns) for g in gone] == [("door-uuid", None)]
    assert nc.sent[-1][1]["since"] is None


def test_a_disabled_camera_is_no_longer_repeated():
    nc, clock = Nats(), Clock()
    pub = StateSnapshotPublisher(nc, clock=clock)
    _frame(pub)
    asyncio.run(pub.sweep({}))
    sent = len(nc.sent)
    asyncio.run(pub.republish_all())
    assert len(nc.sent) == sent


def test_a_moved_camera_says_so_and_keeps_saying_it_while_dark():
    """South rebooted into a bush: where a camera points is not a vision field,
    so it holds through the silence, and a restart reads it from Activity."""
    from baba_event_manager.state_snapshot import OFFLINE_AFTER_S

    nc, clock = Nats(), Clock()
    pub = StateSnapshotPublisher(nc, clock=clock)
    _frame(pub)
    assert "moved" not in nc.sent[-1][1], "until the tracker has a verdict"
    asyncio.run(pub.update_vision("west-uuid", "West", [], {}, 0, {}, {}, view_moved_ns=0))
    assert (nc.sent[-1][1]["moved"], nc.sent[-1][1]["moved_since"]) == (False, None)
    moved = clock.ns - 600 * 1_000_000_000
    asyncio.run(pub.update_vision("west-uuid", "West", [], {}, 0, {}, {}, view_moved_ns=moved))
    body = nc.sent[-1][1]
    assert body["moved"] is True
    assert body["moved_since"] == datetime.fromtimestamp(moved / 1e9, tz=UTC).isoformat()
    asyncio.run(pub.update_vision("west-uuid", "West", [], {}, 0, {}, {}))
    assert nc.sent[-1][1]["moved"] is True, "no verdict keeps the last one"

    clock.advance(OFFLINE_AFTER_S)
    asyncio.run(pub.sweep({"west-uuid": "West"}))
    assert (nc.sent[-1][1]["online"], nc.sent[-1][1]["moved"]) == (False, True)

    again = StateSnapshotPublisher(nc, clock=clock)
    since = datetime(2026, 12, 4, 19, 15, tzinfo=UTC)
    again.seed("south-uuid", "South", offline_since=None, last_frame=None, moved_since=since)
    asyncio.run(again.update_light("south-uuid", "South", "ir"))
    assert (nc.sent[-1][1]["moved"], nc.sent[-1][1]["moved_since"]) == (True, since.isoformat())
