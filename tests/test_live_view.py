"""A grid still names the ring frame it is and how old it is, and a client
holding a frame can ask for the next one instead of the same one again.

A tile that re-asks the moment a frame lands would otherwise make the api
encode the newest frame over and over while the ring holds the same one — the
two thirds of duplicate encoding the MJPEG stream was removed for, at network
round-trip speed. With `after` the request is held until the ring moves on,
and a quiet camera answers 204 instead of a copy.
"""

import asyncio
import time
from types import SimpleNamespace
from uuid import UUID

import httpx
import msgspec
import numpy as np
from baba_api import live_view
from baba_api.auth import AuthUser, current_user
from baba_api.live_view import TrackCache, live_router
from baba_core.frame_ring import PIXEL_FORMAT_RGB, RingFrame
from baba_core.wire import TracksMessage
from fastapi import FastAPI

CAM = UUID(int=7)
SLUG = "west"


class _Ring:
    """The one camera's ring: `push` is the ingestor writing a frame."""

    def __init__(self) -> None:
        self.frame: RingFrame | None = None

    def push(self, sequence: int, *, age_s: float = 0.2) -> None:
        self.frame = RingFrame(
            sequence=sequence,
            pts_ns=time.time_ns() - int(age_s * 1e9),
            pixels=np.zeros((48, 64, 3), dtype=np.uint8),
            pixel_format=PIXEL_FORMAT_RGB,
            width=64,
            height=48,
        )


class _Pool:
    async def fetchrow(self, sql, *args):
        return {"slug": SLUG} if args[0] == CAM else None


def _app(monkeypatch, ring: _Ring) -> tuple[FastAPI, TrackCache]:
    class Reader:
        def __init__(self, slug: str) -> None:
            assert slug == SLUG

        def get_latest(self):
            return ring.frame

        def detach(self) -> None:
            pass

    monkeypatch.setattr(live_view, "FrameRingReader", Reader)
    app = FastAPI()
    app.include_router(live_router)
    app.state.pool = _Pool()
    app.state.track_cache = cache = TrackCache()
    app.dependency_overrides[current_user] = lambda: AuthUser(
        id=UUID(int=1), username="viewer", role="viewer"
    )
    return app, cache


def _tracked(cache: TrackCache, sequence: int) -> asyncio.Task:
    """The tracker reporting it processed `sequence`, as the bus delivers it."""
    data = msgspec.msgpack.encode(
        TracksMessage(camera_id=SLUG, sequence=sequence, timestamp_ns=time.time_ns(), tracks=[])
    )
    return asyncio.ensure_future(cache._on_message(SimpleNamespace(data=data)))


def _run(app: FastAPI, body):
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://baba") as client:
            return await body(client)

    return asyncio.run(go())


URL = f"/cameras/{CAM}/live.jpg"


def test_a_still_names_its_frame_and_its_age(monkeypatch):
    ring = _Ring()
    ring.push(41, age_s=0.75)
    app, _ = _app(monkeypatch, ring)
    r = _run(app, lambda c: c.get(URL))
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg" and len(r.content) > 0
    assert r.headers["x-frame-seq"] == "41"
    age = int(r.headers["x-frame-age-ms"])
    assert 700 <= age < 5000, age


def test_nothing_new_within_the_wait_is_a_204_not_a_copy(monkeypatch):
    ring = _Ring()
    ring.push(41)
    app, _ = _app(monkeypatch, ring)
    t0 = time.monotonic()
    r = _run(app, lambda c: c.get(URL, params={"after": 41, "wait": 0.3}))
    took = time.monotonic() - t0
    assert r.status_code == 204, r.status_code
    assert r.content == b""
    assert r.headers["x-frame-seq"] == "41"
    assert 0.25 <= took < 2.0, took


def test_the_next_frame_is_served_as_soon_as_the_tracker_has_it(monkeypatch):
    ring = _Ring()
    ring.push(41)
    app, cache = _app(monkeypatch, ring)

    async def body(client):
        async def ingest():
            await asyncio.sleep(0.2)
            ring.push(42)
            await _tracked(cache, 42)

        t0 = time.monotonic()
        r, _ = await asyncio.gather(client.get(URL, params={"after": 41, "wait": 4}), ingest())
        return r, time.monotonic() - t0

    r, took = _run(app, body)
    assert r.status_code == 200
    assert r.headers["x-frame-seq"] == "42"
    assert took < 0.8, f"held {took:.2f} s after the frame arrived"


def test_a_ring_that_moves_on_without_the_tracker_still_reaches_the_tile(monkeypatch):
    ring = _Ring()
    ring.push(41)
    app, _ = _app(monkeypatch, ring)

    async def body(client):
        async def ingest():
            await asyncio.sleep(0.1)
            ring.push(42)

        r, _ = await asyncio.gather(client.get(URL, params={"after": 41, "wait": 4}), ingest())
        return r

    r = _run(app, body)
    assert r.status_code == 200
    assert r.headers["x-frame-seq"] == "42"


def test_a_sequence_that_went_backwards_is_a_new_frame(monkeypatch):
    ring = _Ring()
    ring.push(3)  # the ingestor restarted and counts from the start again
    app, _ = _app(monkeypatch, ring)
    t0 = time.monotonic()
    r = _run(app, lambda c: c.get(URL, params={"after": 41, "wait": 4}))
    assert r.status_code == 200
    assert r.headers["x-frame-seq"] == "3"
    assert time.monotonic() - t0 < 1.0


def test_the_wait_is_bounded(monkeypatch):
    ring = _Ring()
    ring.push(41)
    app, _ = _app(monkeypatch, ring)
    r = _run(app, lambda c: c.get(URL, params={"after": 41, "wait": 30}))
    assert r.status_code == 422


def test_an_empty_ring_is_a_503(monkeypatch):
    app, _ = _app(monkeypatch, _Ring())
    r = _run(app, lambda c: c.get(URL, params={"after": 41, "wait": 0.2}))
    assert r.status_code == 503


def test_one_frame_is_encoded_once_however_many_tiles_ask(monkeypatch):
    ring = _Ring()
    ring.push(41)
    app, _ = _app(monkeypatch, ring)
    monkeypatch.setattr(live_view, "_last_jpeg", {})
    monkeypatch.setattr(live_view, "_encode_locks", {})
    encoded: list[int] = []
    real = live_view._encode

    def counting(rf, slug, cache):
        encoded.append(rf.sequence)
        return real(rf, slug, cache)

    monkeypatch.setattr(live_view, "_encode", counting)

    async def body(client):
        first = await asyncio.gather(
            *(client.get(URL, params={"boxes": "false"}) for _ in range(3))
        )
        ring.push(42)
        second = await client.get(URL, params={"boxes": "false"})
        boxed = await client.get(URL)
        return first, second, boxed

    first, second, boxed = _run(app, body)
    assert [r.status_code for r in first] == [200, 200, 200]
    assert len({r.content for r in first}) == 1
    assert second.headers["x-frame-seq"] == "42"
    assert boxed.headers["x-frame-seq"] == "42"
    assert encoded.count(41) == 1, encoded
    assert encoded.count(42) == 2, "a frame with boxes is a different picture"
