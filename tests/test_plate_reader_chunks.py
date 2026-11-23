"""The plate reader's native work stays inside its deadline, and a read that
takes the process down is not handed back to it on restart (22.11, 03:00-03:10:
six exits in a row on the same tracks)."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import cv2
import numpy as np
import pytest
from baba_state_evaluator import plate_reader as pr
from baba_state_evaluator.plate_reader import PlateReader

FPS = 20.0
T0 = datetime(2026, 11, 22, 2, 0, tzinfo=UTC)


class _Stack:
    def __init__(self) -> None:
        self.frames = 0

    def read(self, rgb):
        self.frames += 1
        return []


@pytest.fixture
def segment(tmp_path: Path) -> Path:
    path = tmp_path / "seg.avi"
    out = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), FPS, (96, 64))
    assert out.isOpened()
    for i in range(120):
        out.write(np.full((64, 96, 3), i, dtype=np.uint8))
    out.release()
    return path


def _every_frame(n: int) -> list[datetime]:
    return [T0 + timedelta(seconds=i / FPS) for i in range(n)]


WHOLE = [(0.0, 0.0, 1.0, 1.0)]


def test_a_dense_scan_stops_at_its_chunk_and_hands_the_rest_back(segment, monkeypatch):
    monkeypatch.setattr(pr, "_CHUNK_FRAMES", 10)
    stack = _Stack()
    reader = PlateReader(None, segment.parent, stack)
    targets = _every_frame(100)

    used, hits, rest = reader._scan_segment(segment, T0, targets, [], 1000, None,
                                            WHOLE, True)

    assert (used, hits, stack.frames) == (10, [], 10)
    assert rest == targets[10:]


def test_seeks_are_charged_as_the_footage_they_decode(segment, monkeypatch):
    monkeypatch.setattr(pr, "_CHUNK_DECODES", 200)
    reader = PlateReader(None, segment.parent, _Stack())
    targets = _every_frame(100)[::4]

    used, _, rest = reader._scan_segment(segment, T0, targets, [], 1000, None,
                                         WHOLE, False)

    # 2.5 s of footage per seek at 20 fps is 50 frames: four seeks fill 200.
    assert used == 4
    assert rest == targets[4:]


def test_a_finished_scan_leaves_nothing_behind(segment):
    reader = PlateReader(None, segment.parent, _Stack())
    used, _, rest = reader._scan_segment(segment, T0, _every_frame(5), [], 1000,
                                         None, WHOLE, True)
    assert (used, rest) == (5, [])


class _Pool:
    def __init__(self, rows) -> None:
        self.rows = rows
        self.executed: list[tuple] = []

    async def fetch(self, sql, *args):
        return self.rows

    async def execute(self, sql, *args):
        self.executed.append((" ".join(sql.split()), *args))


def test_the_window_is_read_through_bounded_calls_with_their_own_deadline(segment, monkeypatch):
    monkeypatch.setattr(pr, "_CHUNK_FRAMES", 10)
    calls: list[tuple[int, float]] = []

    async def native(fn, *args, timeout_s):
        used, hits, rest = fn(*args)
        calls.append((used, timeout_s))
        return used, hits, rest

    monkeypatch.setattr(pr, "run_native", native)
    pool = _Pool([{"path": segment.name, "started_at": T0, "ended_at": None}])
    stack = _Stack()
    reader = PlateReader(pool, segment.parent, stack)
    targets = _every_frame(100)

    asyncio.run(reader._scan_window(
        {"camera_id": None, "downscale_max_edge": None},
        T0, targets[-1] + timedelta(seconds=1), targets, [], WHOLE, 1000,
        sequential=True,
    ))

    assert stack.frames == 100
    assert calls == [(10, pr._CHUNK_DEADLINE_S)] * 10


def test_a_track_is_concluded_before_it_is_read(monkeypatch):
    track = {"id": "t1"}
    pool = _Pool([track])
    reader = PlateReader(pool, Path("/nonexistent"), _Stack())
    seen: list[list] = []

    async def read(r):
        seen.append(list(pool.executed))

    monkeypatch.setattr(reader, "_read_track", read)
    asyncio.run(reader._sweep())

    assert len(seen[0]) == 1
    sql, tid, text, *_ = seen[0][0]
    assert sql.startswith("UPDATE tracks SET plate_text = $2")
    assert (tid, text) == ("t1", "")


def test_an_ordinary_failure_puts_the_track_back(monkeypatch):
    pool = _Pool([{"id": "t1"}])
    reader = PlateReader(pool, Path("/nonexistent"), _Stack())

    async def read(r):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(reader, "_read_track", read)
    asyncio.run(reader._sweep())

    sql, tid = pool.executed[-1]
    assert sql == "UPDATE tracks SET plate_text = NULL WHERE id = $1 AND plate_text = ''"
    assert tid == "t1"


def test_named_models_that_do_not_load_take_the_reader_down(monkeypatch):
    from baba_state_evaluator import plate_service

    monkeypatch.setenv("BABA_PLATE_DETECTOR", "yolo-v9-t-384")
    monkeypatch.setenv("BABA_PLATE_OCR", "")
    monkeypatch.setattr(plate_service, "make_plate_stack", lambda *a, **k: None)
    with pytest.raises(SystemExit, match="did not load"):
        asyncio.run(plate_service._run())
