"""The place registry, against real SQL: who stands on a place and when it left.

A filter that keeps Activity readable must not decide whether a car arrived
(08.12 18:57, P2 left with no episode), and a view that goes blind must not hand
the vote to a view that is wrong (07.12 23:59, a departure announced for a car
that stood until 09:12).
"""

import asyncio
import json
from types import SimpleNamespace

import asyncpg
from baba_core.occupancy import (
    claim_place,
    name_departures,
    open_missing_episodes,
    reconcile_places,
)
from baba_state_evaluator.__main__ import RegionConfig, StateEvaluator

_POLYGON = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]]
_STATES = ["present", "empty", "blinded"]


def _run(pg: str, body) -> None:
    async def main():
        pool = await asyncpg.create_pool(pg, min_size=1, max_size=3)
        try:
            await body(pool)
        finally:
            await pool.close()

    asyncio.run(main())


async def _view(pool, slug: str, place: str = "P2") -> RegionConfig:
    cam = await pool.fetchval(
        "INSERT INTO cameras (name, slug, stream_url) VALUES ($1, $1, 'rtsp://go2rtc/x')"
        " RETURNING id",
        slug,
    )
    rid = await pool.fetchval(
        "INSERT INTO scene_regions (camera_id, name, polygon, states, place)"
        " VALUES ($1, $2, $3::jsonb, $4, $2) RETURNING id",
        cam,
        place,
        json.dumps(_POLYGON),
        _STATES,
    )
    return RegionConfig(
        id=rid,
        camera_id=cam,
        camera_slug=slug,
        name=place,
        polygon=_POLYGON,
        states=_STATES,
        sample_interval_s=2,
        hysteresis_n=3,
        unknown_margin=0.4,
        enabled=True,
        place=place,
    )


def _evaluator(pool) -> StateEvaluator:
    ev = StateEvaluator.__new__(StateEvaluator)
    ev._pool = pool
    ev._stats = SimpleNamespace(incr=lambda *_: None)
    return ev


async def _car(pool, camera, suppressed: str | None) -> None:
    await pool.execute(
        "INSERT INTO tracks_all (camera_id, local_track_id, class_id, class_name,"
        " started_at, ended_at, n_observations, ever_active, suppressed_reason)"
        " VALUES ($1, 1, 2, 'car', now() - interval '40 seconds',"
        "         now() - interval '5 seconds', 173, true, $2)",
        camera,
        suppressed,
    )


async def _open(pool, place: str = "P2"):
    return await pool.fetchrow(
        "SELECT id, occupied_since FROM place_occupancy WHERE place = $1 AND released_at IS NULL",
        place,
    )


async def _reading(pool, cam, plate, gid=None):
    return await pool.fetchval(
        "INSERT INTO plate_reads(camera_id, plate_text, global_id, readings, read_at) "
        "VALUES ($1, $2, $3, 5, now() - interval '20 seconds') RETURNING id",
        cam,
        plate,
        gid,
    )


def test_one_car_seen_twice_is_one_candidate_but_two_cars_are_ambiguous(pg):
    from uuid import uuid4

    async def body(pool):
        a = await _view(pool, "shed")
        b = await _view(pool, "west")
        gid = uuid4()
        await pool.execute("INSERT INTO place_occupancy(place,evidence) VALUES ('P2','unknown')")
        await _reading(pool, a.camera_id, "ONE123", gid)
        await _reading(pool, b.camera_id, "ONE123", gid)
        conflict = await _reading(pool, b.camera_id, "TWO456", uuid4())
        async with pool.acquire() as conn:
            await reconcile_places(conn)
            assert not await conn.fetchval("SELECT plate_read_id FROM place_occupancy")
            await conn.execute("DELETE FROM plate_reads WHERE id = $1", conflict)
            await reconcile_places(conn)
            assert await conn.fetchval("SELECT global_id FROM place_occupancy") == gid

    _run(pg, body)


def test_one_approach_cannot_choose_between_simultaneous_fills_or_releases(pg):
    async def body(pool):
        a = await _view(pool, "west")
        await pool.execute(
            "INSERT INTO place_occupancy(place,evidence) VALUES ('P1','unknown'),('P2','unknown')"
        )
        rid = await _reading(pool, a.camera_id, "ONE123")
        async with pool.acquire() as conn:
            await reconcile_places(conn)
            assert not await conn.fetchval("SELECT count(plate_read_id) FROM place_occupancy")
            await conn.execute("UPDATE place_occupancy SET released_at = now()")
            await name_departures(conn)
            assert not await conn.fetchval("SELECT count(plate_read_id) FROM place_occupancy")
            await conn.execute("DELETE FROM place_occupancy WHERE place='P1'")
            await name_departures(conn)
            assert await conn.fetchval("SELECT plate_read_id FROM place_occupancy") == rid

    _run(pg, body)


def test_a_delayed_fill_includes_the_earlier_approach_even_for_hidden_tracks(pg, tmp_path):
    from datetime import timedelta

    from baba_state_evaluator.plate_reader import PlateReader

    async def body(pool):
        view = await _view(pool, "west")
        await _car(pool, view.camera_id, "off-zone")
        await pool.execute(
            "INSERT INTO place_occupancy(place,evidence,occupied_since) "
            "VALUES ('P2','unknown',now()-interval '10 minutes')"
        )
        await pool.execute(
            "UPDATE tracks_all SET started_at = now()-interval '12 minutes', "
            "ended_at = now()-interval '11 minutes' WHERE camera_id=$1",
            view.camera_id,
        )
        await pool.execute(
            "INSERT INTO zones(camera_id,name,polygon,kind) VALUES ($1,'approach',$2::jsonb,'alpr')",
            view.camera_id,
            json.dumps(_POLYGON),
        )
        reader = PlateReader(pool, tmp_path, None)
        scans = []

        async def scan(cam, lo, hi, targets, *args, **kwargs):
            scans.append((hi - lo, len(targets)))
            return []

        reader._scan_window = scan
        await reader._sweep_fills()
        assert len(scans) == 1
        span, frames = scans[0]
        assert timedelta(seconds=159) < span < timedelta(seconds=161)
        assert frames >= 636

    _run(pg, body)


def test_a_car_hidden_from_activity_by_the_dwell_filter_still_arrived(pg):
    """08.12 18:57: west and shed each saw the car drive onto P2 for under the
    dwell, both tracks went `sub-dwell`, and the claim found no vehicle."""

    async def body(pool):
        west = await _view(pool, "west")
        await _car(pool, west.camera_id, "sub-dwell")
        async with pool.acquire() as conn:
            await claim_place(conn, "P2")
        assert await _open(pool) is not None

    _run(pg, body)


def test_the_repair_opens_a_place_whose_arrival_was_suppressed(pg):
    async def body(pool):
        shed = await _view(pool, "shed")
        await _car(pool, shed.camera_id, "off-zone")
        await pool.execute(
            "INSERT INTO scene_region_status (region_id, current_state,"
            " current_state_since, last_label_raw, sighted_state)"
            " VALUES ($1, 'present', now() - interval '10 seconds', 'present', 'present')",
            shed.id,
        )
        async with pool.acquire() as conn:
            await open_missing_episodes(conn)
        assert await _open(pool) is not None

    _run(pg, body)


def test_no_car_at_all_still_opens_nothing(pg):
    async def body(pool):
        await _view(pool, "west")
        async with pool.acquire() as conn:
            await claim_place(conn, "P2")
        assert await _open(pool) is None

    _run(pg, body)


async def _both_present(pool):
    """West and shed both on P2 with the car standing there."""
    west, shed = await _view(pool, "west"), await _view(pool, "shed")
    await _car(pool, west.camera_id, None)
    ev = _evaluator(pool)
    for view in (west, shed):
        await ev._commit_transition(view, "empty", "present", 0.1)
    assert await _open(pool) is not None
    return ev, west, shed


def test_a_view_going_blind_does_not_hand_the_vote_to_a_wrong_one(pg):
    """07.12: shed `present -> empty` at 22:52 (wrong), west `present ->
    blinded` at 23:59:21, west back to `present` at 00:00:35, the car leaves
    at 09:12. One departure, at 09:12."""

    async def body(pool):
        ev, west, shed = await _both_present(pool)
        await ev._commit_transition(shed, "present", "empty", 0.27)
        assert await _open(pool) is not None, "west still sees the car"
        await ev._commit_transition(west, "present", "blinded", 0.0)
        assert await _open(pool) is not None, (
            "west went blind looking at the car; shed's empty alone released it"
        )
        await ev._commit_transition(west, "blinded", "present", 0.1)
        assert await _open(pool) is not None
        await ev._commit_transition(west, "present", "empty", 0.1)
        assert await _open(pool) is None, "the real departure must still release"

    _run(pg, body)


def test_a_view_that_went_blind_on_an_empty_place_does_not_hold_it(pg):
    async def body(pool):
        ev, west, shed = await _both_present(pool)
        await ev._commit_transition(west, "present", "empty", 0.1)
        await ev._commit_transition(west, "empty", "blinded", 0.0)
        await ev._commit_transition(shed, "present", "empty", 0.1)
        assert await _open(pool) is None

    _run(pg, body)


def test_a_view_blind_for_good_holds_until_it_sees_again(pg):
    async def body(pool):
        ev, west, shed = await _both_present(pool)
        await ev._commit_transition(west, "present", "blinded", 0.0)
        await ev._commit_transition(shed, "present", "empty", 0.1)
        assert await _open(pool) is not None
        await ev._commit_transition(west, "blinded", "empty", 0.1)
        assert await _open(pool) is None, "seeing empty again releases the place"

    _run(pg, body)


def test_a_frameless_view_that_saw_the_car_holds_it(pg):
    """A camera that stops producing frames keeps its `present` but goes
    `stale`, which drops it from the vote just like `blinded` does."""

    async def body(pool):
        ev, west, shed = await _both_present(pool)
        await ev._status_mark_stale(west.id)
        await ev._commit_transition(shed, "present", "empty", 0.1)
        assert await _open(pool) is not None

    _run(pg, body)
