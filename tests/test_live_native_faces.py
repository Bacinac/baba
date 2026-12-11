"""A live track's small face is read again from the segment being written.

The ring is a downscaled preview: on the patio the faces it gave Ivo were
32-69 px, under the floor that may name anybody, while the same moments in the
recording were 73-106 px and named him. The live reader finds the ring's frame
in the recording by what it shows, because the sample's timestamp does not say
where that frame is (it lies 1.43-1.98 s earlier, measured 10.12), and it
reads a track only until the track has enough faces to be named.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import baba_embedder.native_faces as nf
import cv2
import numpy as np
import pytest

FPS = 15
W, H = 320, 160
BOX = (100.0, 40.0, 180.0, 140.0)


def _frame(n: int) -> np.ndarray:
    """A frame whose person region differs from every other frame's."""
    blocks = np.random.default_rng(n).integers(0, 255, (H // 20, W // 20, 3), dtype=np.uint8)
    return np.repeat(np.repeat(blocks, 20, axis=0), 20, axis=1)


@pytest.fixture
def segment(tmp_path):
    path = tmp_path / "2026-12-10_08-46-00.mp4"
    out = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), FPS, (W, H))
    for n in range(10 * FPS):
        out.write(_frame(n))
    out.release()
    return path


def _ring_ref(n: int) -> np.ndarray:
    x1, y1, x2, y2 = (int(v) for v in BOX)
    crop = cv2.cvtColor(_frame(n)[y1:y2, x1:x2], cv2.COLOR_BGR2RGB)
    return nf.ring_reference(crop)


def test_the_frame_the_ring_saw_is_found_where_it_lies(segment):
    start = datetime(2026, 12, 10, 8, 46, tzinfo=UTC)
    seen = 5 * FPS                       # the frame the ring showed
    claimed = start + timedelta(seconds=6.6)  # where its timestamp says it is
    win = nf.read_window(segment, start, claimed, BOX, W, _ring_ref(seen), nf._WINDOW_COLD)
    assert isinstance(win, nf.Window)
    assert win.lag == pytest.approx(seen / FPS - 6.6, abs=1e-6)
    assert len(win.crops) == nf._ALIGNED_TRIES


def test_a_window_the_open_segment_has_not_reached_says_not_yet(segment):
    start = datetime(2026, 12, 10, 8, 46, tzinfo=UTC)
    claimed = start + timedelta(seconds=8.0)
    got = nf.read_window(segment, start, claimed, BOX, W, _ring_ref(0), (-0.2, 0.5),
                         open_segment=True)
    assert got == nf._NOT_YET


def test_the_window_narrows_to_where_frames_have_been_found():
    lag = nf.RecordingLag()
    assert lag.window("patio") == nf._WINDOW_COLD
    for v in (-1.5, -1.9, -1.6, None):
        lag.learn("patio", v)
    lo, hi = lag.window("patio")
    assert (lo, hi) == pytest.approx((-1.6 - nf._WINDOW_HALF, -1.6 + nf._WINDOW_HALF))
    assert lag.window("gate") == nf._WINDOW_COLD


class FakePool:
    def __init__(self):
        self.executed = []

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


def _live(stats=None):
    return nf.LiveNativeFaces(FakePool(), nf.Path("/media"), object(), "topofr",
                              nf.Path("/nonexistent"), lock=asyncio.Lock(),
                              lag=nf.RecordingLag(), stats=stats)


def _sample(tid=7, sid="s1", px=38.0):
    return nf.LiveSample(slug="patio", camera_id="cam", local_track_id=tid, sample_id=sid,
                         captured_at=datetime.now(UTC), bbox=BOX, ring_edge=1280,
                         ref=np.zeros((4, 4), np.float32), ring_px=px)


def test_a_track_waits_for_one_read_at_a_time():
    async def main():
        live = _live()
        assert live.offer(_sample())
        assert not live.offer(_sample(sid="s2"))     # one already waits
        live._tracks[("patio", 7)].waiting = False
        assert not live.offer(_sample(sid="s3"))     # read a moment ago
        live._tracks[("patio", 7)].last_offer -= nf._LIVE_MIN_GAP_S
        assert live.offer(_sample(sid="s4"))
    asyncio.run(main())


def test_a_full_queue_drops_and_counts_it():
    stats = SimpleNamespace(seen=[], incr=lambda name: stats.seen.append(name))

    async def main():
        live = _live(stats)
        for tid in range(nf._LIVE_QUEUE):
            assert live.offer(_sample(tid=tid))
        assert not live.offer(_sample(tid=99))
    asyncio.run(main())
    assert stats.seen == ["native_live_dropped"]


def test_a_track_with_enough_faces_is_not_read_again():
    async def main():
        live = _live()
        face = nf.NativeFace(np.ones(4, np.float32), np.zeros((112, 112, 3), np.uint8),
                             96.0, 0.8, 0.1, True)

        async def read(_sample):
            return face
        live._read = read
        for n in range(nf._LIVE_FACES_PER_TRACK):
            s = _sample(sid=f"s{n}")
            assert live.offer(s)
            await live._handle(await live._queue.get())
            live._tracks[("patio", 7)].last_offer -= nf._LIVE_MIN_GAP_S
        assert len(live._pool.executed) == nf._LIVE_FACES_PER_TRACK
        assert not live.offer(_sample(sid="late"))
    asyncio.run(main())


def test_a_face_no_bigger_than_the_ring_is_not_filed():
    async def main():
        live = _live()
        small = nf.NativeFace(np.ones(4, np.float32), np.zeros((112, 112, 3), np.uint8),
                              30.0, 0.8, 0.1, True)

        async def read(_sample):
            return small
        live._read = read
        assert live.offer(_sample(px=38.0))
        await live._handle(await live._queue.get())
        assert live._pool.executed == []
        assert live._tracks[("patio", 7)].waiting is False
    asyncio.run(main())
