"""Which segments an index pass reads off the disk and writes to the table.

Every ffmpeg session ended with a pass over every file in the camera's
directory, one UPSERT each, before the camera was reconnected: 10,000 to
15,000 files per camera, 25 s in a quiet hour and close to seven minutes under
load, and that was the gap in the recording on every stream drop and every
restart (E1.21, E1.22).
"""

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta

import pytest
from baba_recorder.config import CameraSpec, RecorderConfig
from baba_recorder.worker import CameraRecorder, _list_segment_names

BASE = datetime(2026, 11, 22, 5, 0, tzinfo=UTC)


class _Pool:
    def __init__(self, closed=()):
        self.closed = set(closed)
        self.fetches = 0
        self.writes: list[dict[str, datetime | None]] = []
        self.started: dict[str, datetime] = {}
        self.fail = False

    async def fetch(self, _sql, *_args):
        self.fetches += 1
        return [{"path": p} for p in self.closed]

    async def execute(self, _sql, *args):
        if self.fail:
            raise ConnectionError("database down")
        _camera, started, ended, _durations, paths, _sizes, _codec = args
        names = [p.rsplit("/", 1)[1] for p in paths]
        self.writes.append(dict(zip(names, ended, strict=True)))
        for name, at in zip(names, started, strict=True):
            self.started.setdefault(name, at)


def _segments(out, first, count):
    names = []
    for i in range(first, first + count):
        start = BASE + timedelta(seconds=300 * i)
        name = start.strftime("%Y-%m-%d_%H-%M-%S.mp4")
        (out / name).write_bytes(b"segment")
        end = (start + timedelta(seconds=300)).timestamp()
        os.utime(out / name, (end, end))
        names.append(name)
    return names


def _worker(tmp_path, pool):
    out = tmp_path / "segments" / "yard"
    out.mkdir(parents=True)
    worker = CameraRecorder(
        CameraSpec(id="0", slug="yard", stream_url="rtsp://unused"),
        RecorderConfig(
            dsn="",
            media_path=tmp_path,
            segment_seconds=300,
            rtsp_timeout_us=1,
            poll_seconds=5,
            retention_check_seconds=300,
            go2rtc_rtsp_base="rtsp://unused",
        ),
        pool,
    )
    return worker, out


def _pass(worker, out, *, closing=False):
    asyncio.run(worker._index_once(out, also_close_pending=closing))


def test_cold_start_writes_only_what_the_table_does_not_hold_closed(tmp_path):
    pool = _Pool()
    worker, out = _worker(tmp_path, pool)
    names = _segments(out, 0, 20)
    pool.closed = {f"segments/yard/{n}" for n in names[:15]}

    _pass(worker, out)

    assert list(pool.writes[-1]) == names[15:]
    assert pool.writes[-1][names[-1]] is None, "the newest is still being written"
    assert all(pool.writes[-1][n] is not None for n in names[15:-1])


def test_the_last_pass_of_a_session_reads_only_the_tail(tmp_path):
    pool = _Pool()
    worker, out = _worker(tmp_path, pool)
    names = _segments(out, 0, 2000)

    _pass(worker, out, closing=True)

    assert pool.fetches == 0, "no reconciliation with the table before the reconnect"
    assert list(pool.writes[-1]) == names[-2:]
    assert all(ended is not None for ended in pool.writes[-1].values()), "both closed"

    _pass(worker, out)
    assert pool.fetches == 1 and list(pool.writes[-1]) == names, (
        "the cold-start reconciliation still runs, while ffmpeg records"
    )


def test_a_steady_pass_reads_the_trailing_two_and_what_is_new(tmp_path):
    pool = _Pool()
    worker, out = _worker(tmp_path, pool)
    names = _segments(out, 0, 10)
    _pass(worker, out)

    _pass(worker, out)
    assert list(pool.writes[-1]) == names[-2:]

    names += _segments(out, 10, 2)
    _pass(worker, out)
    assert list(pool.writes[-1]) == names[9:]
    assert pool.writes[-1][names[9]] == BASE + timedelta(seconds=300 * 10)
    assert pool.fetches == 1, "the table is read once, at cold start"

    _pass(worker, out, closing=True)
    assert list(pool.writes[-1]) == names[-2:]
    assert pool.writes[-1][names[-1]] is not None


def test_a_failed_closing_pass_is_caught_up_by_the_next_session(tmp_path):
    pool = _Pool()
    worker, out = _worker(tmp_path, pool)
    names = _segments(out, 0, 10)
    _pass(worker, out)

    pool.fail = True
    with pytest.raises(ConnectionError):
        _pass(worker, out, closing=True)
    pool.fail = False

    names += _segments(out, 20, 3)
    _pass(worker, out)
    assert names[9] in pool.writes[-1]
    assert pool.writes[-1][names[9]] is not None, "the segment open at the failure is closed"


def test_the_listing_is_segment_names_in_time_order(tmp_path):
    out = tmp_path
    (out / "retention.mp4").write_bytes(b"")
    (out / "notes.txt").write_bytes(b"")
    names = _segments(out, 0, 3)
    assert _list_segment_names(out) == names
    assert _list_segment_names(out / "missing") == []


# A segment's file name holds the second the muxer opened it in; its first
# frame arrived up to a second later (A1.21). ffmpeg reports that time, and the
# index holds it.


def _session(tmp_path, pool, count):
    worker, out = _worker(tmp_path, pool)
    worker._session_started_at = BASE
    return worker, out, _segments(out, 0, count)


def _first_frame(name: str) -> datetime:
    return datetime.strptime(name, "%Y-%m-%d_%H-%M-%S.mp4").replace(tzinfo=UTC) + timedelta(
        seconds=0.7
    )


def test_a_segment_is_indexed_from_its_first_frame_not_its_name(tmp_path):
    pool = _Pool()
    worker, out, names = _session(tmp_path, pool, 3)
    worker._first_frame_at = {n: _first_frame(n) for n in names}

    _pass(worker, out)

    assert pool.started == {n: _first_frame(n) for n in names}


def test_the_open_segment_waits_for_its_first_frame(tmp_path):
    pool = _Pool()
    worker, out, names = _session(tmp_path, pool, 3)
    worker._first_frame_at = {n: _first_frame(n) for n in names[:2]}

    _pass(worker, out)
    assert list(pool.writes[-1]) == names[:2], (
        "a start written from the name would never be corrected"
    )

    worker._first_frame_at[names[2]] = _first_frame(names[2])
    _pass(worker, out)
    assert pool.started[names[2]] == _first_frame(names[2])


def test_a_segment_ffmpeg_never_reported_is_indexed_by_name_and_said_once(tmp_path, caplog):
    pool = _Pool()
    worker, out, names = _session(tmp_path, pool, 3)

    with caplog.at_level(logging.ERROR, logger="baba_recorder.worker"):
        _pass(worker, out, closing=True)
        _pass(worker, out, closing=True)

    assert pool.started[names[-1]] == BASE + timedelta(seconds=600)
    assert len(caplog.records) == 1 and "did not report" in caplog.text


def test_what_an_earlier_process_recorded_is_indexed_by_name_in_silence(tmp_path, caplog):
    pool = _Pool()
    worker, out = _worker(tmp_path, pool)
    names = _segments(out, 0, 3)
    worker._session_started_at = BASE + timedelta(hours=1)

    with caplog.at_level(logging.ERROR, logger="baba_recorder.worker"):
        _pass(worker, out)

    assert pool.started[names[0]] == BASE and caplog.records == []


def test_reconnect_does_not_extend_video_through_the_rtsp_timeout(tmp_path):
    from types import SimpleNamespace

    pool = _Pool()
    worker, out, (name,) = _session(tmp_path, pool, 1)
    worker._first_frame_at[name] = _first_frame(name)
    end = _first_frame(name) + timedelta(seconds=5.85)

    async def close():
        stream = asyncio.StreamReader()
        stream.feed_data(f"{name},0.000000,{end.timestamp():.6f}\n".encode())
        stream.feed_eof()
        await worker._read_packet_ends(SimpleNamespace(stdout=stream))

    asyncio.run(close())
    _pass(worker, out, closing=True)
    assert pool.writes[-1][name] == end

    worker._session_started_at = BASE + timedelta(seconds=300)
    _segments(out, 1, 1)
    _pass(worker, out)
    assert pool.writes[-1][name] == end
