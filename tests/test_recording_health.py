"""Recorder health: which cameras count as no longer recording.

Health read the age of the newest row in `recordings`. When the index fell
behind, every camera read stale while ffmpeg wrote each of them, and the
watchdog restarted the recorder in a loop: a gap of 152 to 199 s on all seven
cameras at every restart (E1.20). It reads the disk now; a slow index is
reported, never restarted for.
"""

from __future__ import annotations

import asyncio
import os
import time

from baba_recorder.config import CameraSpec, RecorderConfig
from baba_recorder.supervisor import RecorderSupervisor
from baba_recorder.worker import CameraRecorder


def _health(tmp_path, *, written_ago: float | None, up_s: float, index_ago: float = 0.0):
    config = RecorderConfig(
        dsn="",
        media_path=tmp_path,
        segment_seconds=60,
        rtsp_timeout_us=1,
        poll_seconds=1,
        retention_check_seconds=1,
        go2rtc_rtsp_base="rtsp://go2rtc:8554",
    )
    sup = RecorderSupervisor(config)
    sup._started -= up_s
    worker = CameraRecorder(
        CameraSpec(id="0", slug="yard", stream_url="rtsp://unused"), config, None
    )
    worker._index_ok_at = time.time() - index_ago
    sup._workers = {"yard": worker}
    out = tmp_path / "segments" / "yard"
    out.mkdir(parents=True)
    if written_ago is not None:
        segment = out / "2026-11-22_05-00-00.mp4"
        segment.write_bytes(b"segment")
        mtime = time.time() - written_ago
        os.utime(segment, (mtime, mtime))
    return asyncio.run(sup.recording_health())


def test_a_restart_longer_than_the_window_is_not_a_dead_camera(tmp_path):
    assert _health(tmp_path, written_ago=240, up_s=30) == (True, [], {})


def test_a_camera_silent_for_the_whole_window_since_start_is_stale(tmp_path):
    assert _health(tmp_path, written_ago=240, up_s=200) == (False, ["yard"], {})


def test_a_camera_with_nothing_on_disk_is_stale(tmp_path):
    assert _health(tmp_path, written_ago=None, up_s=200) == (False, ["yard"], {})


def test_a_camera_with_a_fresh_segment_is_healthy(tmp_path):
    assert _health(tmp_path, written_ago=10, up_s=200) == (True, [], {})


def test_an_index_behind_the_disk_is_reported_not_restarted_for(tmp_path):
    flowing, stale, lag = _health(tmp_path, written_ago=2, up_s=200, index_ago=600)
    assert (flowing, stale) == (True, [])
    assert 590 <= lag["yard"] <= 600


def test_no_cameras_is_healthy(tmp_path):
    sup = RecorderSupervisor(
        RecorderConfig(
            dsn="",
            media_path=tmp_path,
            segment_seconds=60,
            rtsp_timeout_us=1,
            poll_seconds=1,
            retention_check_seconds=1,
            go2rtc_rtsp_base="rtsp://go2rtc:8554",
        )
    )
    assert asyncio.run(sup.recording_health()) == (True, [], {})
