"""The view references outlive the tracker.

Without them a restart after a move would learn wherever the camera now looks
as home and announce its return.
"""

import asyncio

import asyncpg
import numpy as np
from baba_tracker.camera_view import CameraViews, Learned, Reference, ViewStore, signature

# Not a whole second, nor a whole microsecond: a real frame's timestamp.
NOW = 1_765_000_000 * 1_000_000_000 + 123_456_789
T0 = NOW - NOW % 1000
MINUTE = 60_000_000_000


def _look(seed: int) -> np.ndarray:
    return np.random.default_rng(seed).integers(0, 255, (54, 96), dtype=np.uint8)


def test_a_restart_finds_what_the_camera_learned(pg):
    async def body():
        conn = await asyncpg.connect(pg)
        cam = await conn.fetchval(
            "INSERT INTO cameras (name, slug, stream_url) VALUES ('South', 'south', 'rtsp://cam/main') "
            "RETURNING id"
        )
        store = ViewStore(pg)
        await store.start()
        try:
            assert await store.load("south") == []
            views = CameraViews()
            views.load("south", [])
            first = views.observe("south", _look(1), NOW)
            assert first.added.learned_ns == T0
            await store.apply("south", first)
            second = Reference(T0 + MINUTE, T0 + MINUTE, signature(_look(2)))
            await store.apply("south", Learned(added=second))
            await store.apply("south", Learned(added=second))
            await store.touch("south", {first.added.learned_ns: T0 + 5 * MINUTE + 789})

            back = await store.load("south")
            assert [(r.learned_ns, r.matched_ns) for r in back] == [
                (T0, T0 + 5 * MINUTE),
                (T0 + MINUTE, T0 + MINUTE),
            ]
            assert np.array_equal(back[0].cells, first.added.cells)

            await store.touch("south", {T0: T0 + MINUTE})
            assert (await store.load("south"))[0].matched_ns == T0 + 5 * MINUTE

            await conn.execute(
                "INSERT INTO camera_view_refs VALUES ($1, now(), now(), '\\x0102')", cam
            )
            assert len(await store.load("south")) == 2, "a signature of another grid is not read"

            await store.apply("south", Learned(dropped=[T0]))
            assert [r.learned_ns for r in await store.load("south")] == [T0 + MINUTE]
            await conn.execute("DELETE FROM cameras WHERE id = $1", cam)
            assert await conn.fetchval("SELECT count(*) FROM camera_view_refs") == 0
        finally:
            await store.stop()
            await conn.close()

    asyncio.run(body())
