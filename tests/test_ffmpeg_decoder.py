"""A reader that joins a live stream mid-GOP sees missing-reference errors
until the next keyframe. That is the join, not a fault; the same line after the
first frame is frames being lost, and stays loud."""

import asyncio
import itertools
import logging
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import baba_core.ffmpeg_decoder as decoder_module
import pytest
from baba_core.ffmpeg_decoder import FFmpegSubprocessDecoder, rate_filter

for _backend in ("decoder-intel", "decoder-ffmpeg-nvdec", "decoder-software"):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backends" / _backend / "src"))

from baba_decoder_ffmpeg_nvdec.decoder import FFmpegNvdecNV12Decoder  # noqa: E402
from baba_decoder_intel.decoder import FFmpegQsvNV12Decoder, FFmpegVaapiNV12Decoder  # noqa: E402
from baba_decoder_software.decoder import SoftwareDecoder  # noqa: E402

JOINS = [
    b"[hevc @ 0x1] Error constructing the frame RPS.\n",
    b"[vist#0:0/h264 @ 0x1] [dec:h264 @ 0x2] Decoding error: Invalid argument\n",
]


class _Decoder(FFmpegSubprocessDecoder):
    @classmethod
    def is_available(cls) -> bool:
        return True

    def _decoder_for_codec(self, codec):
        return codec

    def _hwaccel_args(self, **_):
        return ["-c:v", "h264"]

    def _scale_filters(self, out_w, out_h):
        return [f"scale={out_w}:{out_h}"]


class _Proc:
    def __init__(self, data: bytes) -> None:
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_data(data)
        self.stderr.feed_eof()


def _levels(caplog, join: bytes, decoding: bool) -> list[int]:
    async def drain():
        decoder = _Decoder()
        decoder._proc = _Proc(join + b"[rtsp @ 0x2] method DESCRIBE failed: 404 Not Found error\n")
        decoder._decoding = decoding
        await decoder._drain_stderr()

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="baba_core.ffmpeg_decoder"):
        asyncio.run(drain())
    return [r.levelno for r in caplog.records]


@pytest.mark.parametrize("join", JOINS)
def test_a_missing_reference_is_the_join_until_the_first_frame(caplog, join):
    assert _levels(caplog, join, decoding=False) == [logging.DEBUG, logging.WARNING]


@pytest.mark.parametrize("join", JOINS)
def test_after_the_first_frame_a_missing_reference_is_frames_lost(caplog, join):
    assert _levels(caplog, join, decoding=True) == [logging.WARNING, logging.WARNING]


@pytest.mark.parametrize("first_frame", [False, True])
def test_a_live_process_with_no_decoded_frames_requests_reconnect(monkeypatch, first_frame):
    async def exercise():
        clock = SimpleNamespace(now=0.0)
        monkeypatch.setattr(
            decoder_module,
            "time",
            SimpleNamespace(
                monotonic=lambda: clock.now,
                monotonic_ns=lambda: 0,
            ),
        )

        class Reader:
            sent = False

            async def readexactly(self, _size):
                if first_frame and not self.sent:
                    self.sent = True
                    return b"\x00" * 6
                await asyncio.sleep(0)
                clock.now += 120.0
                raise TimeoutError

        decoder = _Decoder()
        decoder._proc = SimpleNamespace(returncode=None, stdout=Reader())
        decoder._config = object()
        decoder._out_w = decoder._out_h = 2
        decoder._frame_bytes = 6
        decoder._frame_times.put_nowait((0, 1_796_990_000_000_000))
        frames = decoder.frames(asyncio.Event())
        async with asyncio.timeout(0.2):
            if first_frame:
                array, _pts = await anext(frames)
                assert array.shape == (3, 2)
            with pytest.raises(RuntimeError, match="stopped producing decoded frames"):
                await anext(frames)

    asyncio.run(exercise())


# A frame's time is the wall clock when its packet arrived (A1.21). The decoder
# used to hand over the time it read the decoded frame from the pipe, later by
# the decode: 1.4 to 2 s behind the recording on production.

T0_US = 1_796_990_000_000_000


def _showinfo(n: int, pts_us: int) -> bytes:
    return (
        f"[Parsed_showinfo_4 @ 0x1] n:{n:4d} pts:{pts_us} pts_time:{pts_us / 1e6:.6f} "
        f"duration:  40000 duration_time:0.04    fmt:nv12 cl:left sar:1/1 s:2x2 i:P iskey:0 type:P \n"
        "[Parsed_showinfo_4 @ 0x1] color_range:unknown color_space:unknown\n"
    ).encode()


def _decode(stderr: bytes, n_frames: int):
    """What frames() yields for `n_frames` frames on stdout and `stderr` beside them."""

    async def main():
        decoder = _Decoder()
        stdout, err = asyncio.StreamReader(), asyncio.StreamReader()
        stdout.feed_data(b"\x00" * 6 * n_frames)
        stdout.feed_eof()
        err.feed_data(stderr)
        err.feed_eof()
        decoder._proc = SimpleNamespace(returncode=None, stdout=stdout, stderr=err)
        decoder._config = object()
        decoder._out_w = decoder._out_h = 2
        decoder._frame_bytes = 6
        drain = asyncio.create_task(decoder._drain_stderr())
        times = [pts async for _array, pts in decoder.frames(asyncio.Event())]
        await drain
        return times

    return asyncio.run(main())


@pytest.mark.parametrize(
    "backend", [FFmpegQsvNV12Decoder, FFmpegVaapiNV12Decoder, FFmpegNvdecNV12Decoder, _Decoder]
)
def test_every_ffmpeg_backend_carries_the_packets_arrival_time_out(backend):
    assert "_build_ffmpeg_args" not in vars(backend), "one argv for all, the base's"
    args = backend()._build_ffmpeg_args(
        url="rtsp://go2rtc/yard",
        hw_decoder="h264",
        options={},
        target_fps=4,
        out_w=640,
        out_h=360,
    )
    before_input = args[: args.index("-i")]
    assert before_input[before_input.index("-use_wallclock_as_timestamps") + 1] == "1"
    assert "-copyts" in before_input
    chain = args[args.index("-vf") + 1]
    assert "fps=" not in chain, "fps re-stamps frames onto its own grid"
    assert chain.startswith(rate_filter(4) + ",settb=1/1000000,showinfo=checksum=0,scale"), (
        "the time is read before the vendor's scaler, which may re-stamp"
    )
    assert chain.endswith(",format=nv12")
    assert args[args.index("-fps_mode") + 1] == "passthrough"
    assert args[args.index("-loglevel") + 1] == "info", "showinfo is silent below info"


@pytest.mark.parametrize(
    ("camera_fps", "target_fps", "burst"), [(25, 5, 10), (15, 4, 1), (20, 4, 12)]
)
def test_frames_are_picked_evenly_however_they_arrive(camera_fps, target_fps, burst):
    """ffmpeg itself runs the pick over 30 s of a camera whose frames arrive
    `burst` at a time, all stamped with the moment the burst landed. Each
    frame's number rides in its stamp, ten microseconds a frame."""
    seconds = 30
    gap_ms = round(burst * 1000 / camera_fps)
    stamp = f"1796990000+floor(N/{burst})*{gap_ms}/1000+N*0.00001"
    out = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "info",
            "-nostats",
            "-f",
            "lavfi",
            "-i",
            f"color=s=16x16:r={camera_fps}:d={seconds}",
            "-vf",
            f"settb=1/1000000,setpts=({stamp})/TB,{rate_filter(target_fps)},showinfo=checksum=0",
            "-fps_mode",
            "passthrough",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stderr
    kept = [
        round((int(pts) - 1_796_990_000_000_000) % (gap_ms * 1000) / 10)
        for pts in re.findall(r"n: *\d+ pts: *(\d+) ", out)
    ]
    settled = [b - a for a, b in itertools.pairwise(kept)][len(kept) // 4 :]
    step = camera_fps / target_fps
    assert step - 1.5 <= min(settled) and max(settled) <= step + 1.5, (
        "one frame in every `step`, no bunching"
    )
    assert abs(len(kept) / seconds - target_fps) < 0.3


def test_each_frame_comes_with_the_time_its_packet_arrived():
    stderr = b"Input #0, rtsp, from 'rtsp://go2rtc/yard':\n" + b"".join(
        _showinfo(n, T0_US + n * 250_000) for n in range(3)
    )
    assert _decode(stderr, 3) == [(T0_US + n * 250_000) * 1000 for n in range(3)]


def test_a_frame_ffmpeg_reported_no_time_for_ends_the_session(monkeypatch):
    monkeypatch.setattr(decoder_module, "_FRAME_TIME_WAIT_S", 0.05)
    with pytest.raises(RuntimeError, match="did not report the time of frame 1"):
        _decode(_showinfo(0, T0_US), 2)


def test_a_time_reported_for_another_frame_ends_the_session():
    with pytest.raises(RuntimeError, match="reported the time of frame 1, expected frame 0"):
        _decode(_showinfo(1, T0_US), 1)


def test_showinfo_lines_stay_out_of_the_log(caplog):
    with caplog.at_level(logging.DEBUG, logger="baba_core.ffmpeg_decoder"):
        _decode(_showinfo(0, T0_US), 1)
    assert caplog.records == []


class _AvFrame:
    def __init__(self, pts):
        from fractions import Fraction

        self.pts, self.time_base = pts, Fraction(1, 90_000)

    def to_ndarray(self, format):  # noqa: A002 — PyAV's own keyword, which the decoder passes by name
        import numpy as np

        return np.zeros((2, 2, 3), dtype=np.uint8)


def _software(frames):
    async def main():
        decoder = SoftwareDecoder()
        decoder._config = SimpleNamespace(target_fps=0, max_edge=0)
        pending = iter(frames)
        decoder._container = SimpleNamespace(decode=lambda video: pending)
        return [pts async for _array, pts in decoder.frames(asyncio.Event())]

    return asyncio.run(main())


def test_the_software_decoder_gives_the_same_time():
    pts = T0_US * 90_000 // 1_000_000
    assert _software([_AvFrame(pts), _AvFrame(pts + 9_000)]) == [
        T0_US * 1000,
        T0_US * 1000 + 100_000_000,
    ]


def test_the_software_decoder_refuses_a_frame_without_a_timestamp():
    with pytest.raises(RuntimeError, match="no timestamp"):
        _software([_AvFrame(None)])


def test_the_software_decoder_asks_for_wall_clock_timestamps(monkeypatch):
    opened = {}
    monkeypatch.setitem(
        sys.modules,
        "av",
        SimpleNamespace(open=lambda url, options: opened.update(options) or object()),
    )
    asyncio.run(SoftwareDecoder().open(SimpleNamespace(url="rtsp://go2rtc/yard", options={})))
    assert opened["use_wallclock_as_timestamps"] == "1"
