"""What the recorder repeats from ffmpeg, and how loudly.

Stamping frames with the server's clock gives the frames of one TCP read the
same tick, and the muxer moves each one past the last and says so — 135 times
in half an hour on production, burying the line that does matter: a timestamp
running backwards. The next frame of the burst is then behind the tick the
muxer made up, which is the same burst, not a clock going back.
"""

import asyncio
import logging
import subprocess
import time
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace

import pytest
from baba_recorder.config import CameraSpec, RecorderConfig
from baba_recorder.worker import _REPAIR_TS, CameraRecorder


def _dts(previous: int, current: int) -> str:
    return (
        f"[segment @ 0x5e0] [warning] Non-monotonic DTS in output stream 0:0; previous: {previous}, "
        f"current: {current}; changing to {previous + 1}. This may result in incorrect timestamps"
    )


SAME_TICK = _dts(931687, 931687)
BURST = [_dts(931688, 931687), _dts(931689, 931688), _dts(931690, 931690)]
STEP_BACK = _dts(931691, 900000)
BACKWARDS = _dts(931800, 931600)
PROBE = (
    "[rtsp @ 0x5e0] [warning] DTS discontinuity in stream 0: packet 3 with DTS 161123158764567, "
    "packet 4 with DTS 161123158771001"
)
UNSET = "[segment @ 0x5e0] [warning] Timestamps are unset in a packet for stream 0."
OTHER = "[hevc @ 0x5e0] [error] Error constructing the frame RPS."
QUIET = [
    "[segment @ 0x5e0] [info] Opening '/media/segments/west/2026-12-11_12-00-01.mp4' for writing",
    "[AVIOContext @ 0x5e0] [verbose] Statistics: 88137 bytes written, 0 seeks, 2 writeouts",
    "a=rtpmap:96 H264/90000",
]


def _forward(*lines: str) -> CameraRecorder:
    async def main():
        stderr = asyncio.StreamReader()
        stderr.feed_data("".join(f"{line}\n" for line in lines).encode())
        stderr.feed_eof()
        worker = CameraRecorder(
            CameraSpec(id="0", slug="west", stream_url="rtsp://go2rtc/west"),
            RecorderConfig(
                dsn="",
                media_path=Path("/nonexistent"),
                segment_seconds=60,
                rtsp_timeout_us=1,
                poll_seconds=1,
                retention_check_seconds=1,
                go2rtc_rtsp_base="rtsp://go2rtc:8554",
            ),
            pool=None,
        )
        await worker._forward_stderr(SimpleNamespace(stderr=stderr))
        return worker

    return asyncio.run(main())


def _levels(caplog, *lines: str) -> dict[str, int]:
    with caplog.at_level(logging.DEBUG, logger="baba_recorder.worker"):
        _forward(*lines)
    return {r.getMessage(): r.levelno for r in caplog.records}


def test_a_burst_the_muxer_spreads_is_debug_and_everything_else_stays_a_warning(caplog):
    levels = _levels(caplog, PROBE, SAME_TICK, *BURST, STEP_BACK, BACKWARDS, UNSET, OTHER)
    assert levels == {
        f"[ffmpeg west] {PROBE}": logging.DEBUG,
        f"[ffmpeg west] {SAME_TICK}": logging.DEBUG,
        **{f"[ffmpeg west] {line}": logging.DEBUG for line in BURST},
        f"[ffmpeg west] {STEP_BACK}": logging.WARNING,
        f"[ffmpeg west] {BACKWARDS}": logging.WARNING,
        f"[ffmpeg west] {UNSET}": logging.WARNING,
        f"[ffmpeg west] {OTHER}": logging.WARNING,
    }


def test_what_ffmpeg_says_below_a_warning_is_not_repeated(caplog):
    assert _levels(caplog, *QUIET, OTHER) == {f"[ffmpeg west] {OTHER}": logging.WARNING}


# The muxer counts in its own tick: 90000 a second on ffmpeg 7, 12800 on 6.1
# at 25 fps, as production's recorder image has it.
def _starts(name: str, arrived: float, hz: int) -> str:
    return (
        f"[segment @ 0x5e0] [verbose] segment:'/media/segments/west/{name}' starts with packet "
        f"stream:0 pts:{round(arrived * hz)} pts_time:1.79699e+09 frame:250"
    )


def test_a_segment_starts_when_ffmpeg_says_its_first_frame_arrived(caplog):
    arrived = time.time() - 1.25
    with caplog.at_level(logging.DEBUG, logger="baba_recorder.worker"):
        worker = _forward(_starts("a.mp4", arrived, 90_000), _starts("b.mp4", arrived + 60, 12_800))
    assert caplog.records == []
    assert abs(worker._first_frame_at["a.mp4"].timestamp() - arrived) < 1e-4
    assert abs(worker._first_frame_at["b.mp4"].timestamp() - (arrived + 60)) < 1e-4
    assert worker._first_frame_at["a.mp4"].tzinfo is UTC


def test_a_first_packet_that_is_not_the_wall_clock_is_said_and_not_used(caplog):
    with caplog.at_level(logging.DEBUG, logger="baba_recorder.worker"):
        worker = _forward(_starts("a.mp4", 12.5, 90_000))
    assert worker._first_frame_at == {}
    assert [r.levelno for r in caplog.records] == [logging.ERROR]
    assert "is not the wall clock" in caplog.text


@pytest.mark.parametrize("unstamped", ["NOPTS", "0"])
def test_a_first_packet_without_the_wall_clock_is_put_just_ahead_of_the_next(tmp_path, unstamped):
    """ffmpeg itself runs the recorder's timestamp repair over a stream whose
    first packet missed the wall-clock stamp, as a real camera's does."""
    quiet = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
    source = tmp_path / "source.mkv"
    subprocess.run(
        [
            *quiet,
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=16x16:rate=25",
            "-frames:v",
            "4",
            "-c:v",
            "mjpeg",
            str(source),
        ],
        check=True,
        timeout=60,
    )
    epoch_ms = 1_796_990_000_000
    broken = rf"setts=ts=if(eq(N\,0)\,{unstamped}\,PTS+{epoch_ms})"
    out = subprocess.run(
        [
            *quiet,
            "-i",
            str(source),
            "-c",
            "copy",
            "-bsf:v",
            f"{broken},{_REPAIR_TS}",
            "-f",
            "framecrc",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout
    stamps = [
        tuple(int(v) for v in ln.split(",")[1:3])
        for ln in out.splitlines()
        if not ln.startswith("#")
    ]
    assert stamps == [(epoch_ms + ms, epoch_ms + ms) for ms in (39, 40, 80, 120)]
