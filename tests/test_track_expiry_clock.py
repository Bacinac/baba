"""A track's age is told on its camera's frame clock, which trails the wall
clock by the decode latency, and a camera that fell silent still ages its
tracks."""

import asyncio
import dataclasses
import time

from baba_event_manager.__main__ import EventManager
from baba_event_manager._state import TrackState
from baba_event_manager.config import EventManagerConfig

_S = 1_000_000_000


def _track(at: int) -> TrackState:
    return TrackState(at, at, at, 0, "person", 0.9, 10, (0, 0, 50, 100), 0, 50, 0, 100)


def _sweep(
    tmp_path,
    monkeypatch,
    *,
    frame_lag_s: float,
    last_seen_before_frame_s: float,
    frame_heard_ago_s: float,
) -> bool:
    """Whether a track outlives one sweep at a five-second timeout."""
    monkeypatch.setenv("BABA_GO2RTC_API_PASSWORD", "test")

    async def main() -> bool:
        config = dataclasses.replace(
            EventManagerConfig.from_env(), media_path=str(tmp_path), track_timeout_ms=5000
        )
        em = EventManager(config)
        frame_ns = time.time_ns() - int(frame_lag_s * _S)
        em._state = {"yard": {1: _track(frame_ns - int(last_seen_before_frame_s * _S))}}
        em._frame_clock["yard"] = (frame_ns, time.monotonic_ns() - int(frame_heard_ago_s * _S))
        closed = []

        async def commit(camera, local, rec):
            closed.append(local)

        em._finalize = commit
        try:
            await em._sweep_once()
        finally:
            await em._thumbs.close()
        return not closed and 1 in em._state["yard"]

    return asyncio.run(main())


def test_decode_latency_does_not_shorten_a_tracks_life(tmp_path, monkeypatch):
    # Seen 3 s of frame time ago; against the wall clock that is 7 s.
    assert _sweep(
        tmp_path, monkeypatch, frame_lag_s=4, last_seen_before_frame_s=3, frame_heard_ago_s=0
    )


def test_a_track_unseen_for_the_timeout_in_frame_time_closes(tmp_path, monkeypatch):
    assert not _sweep(
        tmp_path, monkeypatch, frame_lag_s=1, last_seen_before_frame_s=6, frame_heard_ago_s=0
    )


def test_a_silent_camera_still_closes_its_tracks(tmp_path, monkeypatch):
    assert not _sweep(
        tmp_path, monkeypatch, frame_lag_s=7, last_seen_before_frame_s=0, frame_heard_ago_s=6
    )
    assert _sweep(
        tmp_path, monkeypatch, frame_lag_s=5, last_seen_before_frame_s=0, frame_heard_ago_s=4
    )
