"""Shared base for ffmpeg-subprocess video decoders.

Both the NVIDIA (NVDEC/cuvid) and Intel (QSV/VAAPI) hardware decoders run an
ffmpeg subprocess that demuxes RTSP, decodes on vendor silicon, downscales in
the vendor's frame context, downloads to host memory and writes fixed-size raw
frames (RGB24 or flat NV12) to a pipe. Everything except the vendor's hwaccel
options and scaler is identical between them: RTSP ffprobe, aspect-preserving
downscale maths, the argv around the vendor's part, each frame's time,
subprocess lifecycle, the fixed-size read loop with the RGB/NV12 reshape,
stderr draining, and restart-safe teardown.

That common machinery lives here so a new hardware decoder is just:
  - a codec → hardware-decoder-name map (`_decoder_for_codec`)
  - an `is_available()` probe
  - `_hwaccel_args()` and `_scale_filters()`, the vendor's part of the argv

See backends/decoder-ffmpeg-nvdec (CUDA) and backends/decoder-qsv (Intel) for
the two concrete implementations.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from abc import abstractmethod
from collections.abc import AsyncIterator

import numpy as np
from home_core.tasks import spawn

from baba_core.url import mask_credentials
from baba_core.video import DecoderConfig, VideoDecoder

log = logging.getLogger(__name__)

# showinfo's line for one frame: its index among the frames kept and its PTS,
# which the chain's settb has put in microseconds.
_SHOWINFO_FRAME_RE = re.compile(r"\bn: *(\d+) pts: *(\d+) ")
_FRAME_TIME_WAIT_S = 5.0

# A reader joins a live stream mid-GOP, and the decoder reports every picture
# before the next keyframe as missing its references — HEVC by name, H.264 under
# VAAPI as the hwaccel's EINVAL. Before the first frame that is expected; after
# it, the same line means frames are being lost.
_JOINED_MID_GOP = (
    "error constructing the frame rps",
    "could not find ref with poc",
    "decoding error: invalid argument",
)


def scaled_dims(width: int, height: int, max_edge: int) -> tuple[int, int]:
    """Downscaled (W, H) preserving aspect ratio with a max long edge. Rounded
    to even values because hardware YUV scalers don't handle odd dimensions
    cleanly (chroma subsampling)."""
    if max_edge <= 0 or max(width, height) <= max_edge:
        return (width // 2) * 2, (height // 2) * 2
    if width >= height:
        new_w = max_edge
        new_h = max(2, round(height * max_edge / width))
    else:
        new_h = max_edge
        new_w = max(2, round(width * max_edge / height))
    return (new_w // 2) * 2, (new_h // 2) * 2


async def ffprobe_stream(url: str, options: dict[str, str] | None = None) -> tuple[str, int, int]:
    """Ask ffprobe for the first video stream's codec and dimensions. We need
    these before we can pick the `<codec>_<hw>` decoder and compute the scale
    target size — cheaper than opening a real decoder twice.

    Also probes local files (recorded segments), where the transport options
    below are meaningless — `-rtsp_transport` is a private option of the RTSP
    demuxer and ffprobe rejects it outright on an mp4 input, so it is applied
    only to actual RTSP URLs.
    """
    options = options or {}
    args = ["ffprobe", "-hide_banner", "-loglevel", "error"]
    if url.startswith(("rtsp://", "rtsps://")):
        # ffmpeg 8.x renamed the old -stimeout to -timeout (microseconds).
        # Accept either spelling from callers that still mirror PyAV's libav
        # option names.
        socket_timeout_us = options.get("timeout") or options.get("stimeout") or "5000000"
        args += [
            "-rtsp_transport",
            options.get("rtsp_transport", "tcp"),
            "-timeout",
            socket_timeout_us,
        ]
    args += [
        "-print_format",
        "json",
        "-show_streams",
        "-select_streams",
        "v:0",
        url,
    ]
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=15.0)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"ffprobe timeout for {url!r}") from None
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffprobe failed (rc={proc.returncode}): {err.decode(errors='replace').strip()}"
        )
    data = json.loads(out)
    streams = data.get("streams", [])
    if not streams:
        raise RuntimeError(f"ffprobe found no video stream for {url!r}")
    s = streams[0]
    codec = s.get("codec_name", "")
    width = int(s.get("width") or 0)
    height = int(s.get("height") or 0)
    if not codec or width <= 0 or height <= 0:
        raise RuntimeError(
            f"ffprobe returned incomplete stream info: codec={codec!r} {width}x{height}"
        )
    return codec, width, height


def rate_filter(target_fps: int) -> str:
    """The filter that thins the stream to `target_fps`, every k-th frame.

    Not the fps filter: it re-stamps what it keeps onto its own grid, and the
    packet's arrival time is the thing to carry out. Not a pick by that time
    either: frames arrive in bursts (26 to 491 ms apart for a 250 ms step,
    measured on production), and a pick by arrival would look at the scene as
    unevenly. So it counts. Frames arrive at the camera's rate on average
    whatever the bursts, so the mean gap between arrivals is the camera's frame
    time; each frame adds target_fps of those to a credit, and a whole credit
    lets one frame through.

    Registers: 0 this gap, 1 the previous arrival, 2 the mean gap over the last
    hundred frames (a camera that changes its rate at dusk is followed within
    seconds), 3 the credit. A gap counts for a second at most and never for
    less than nothing, so a stall or a stepped clock bends the mean by a
    hundredth of that. select only keeps or drops, so it runs on the hardware
    frame, before the resize."""
    return (
        "select='"
        "st(0,if(n,clip(t-ld(1),0,1),0));"
        "st(1,t);"
        "if(n,st(2,ld(2)+(ld(0)-ld(2))/min(n,100)),0);"
        f"st(3,min(ld(3)+if(n,{target_fps}*ld(2),1),2));"
        "if(gte(ld(3),1),st(3,ld(3)-1)*0+1,0)'"
    )


class FFmpegSubprocessDecoder(VideoDecoder):
    """Vendor-neutral ffmpeg-subprocess decoder. Subclasses supply the codec
    map, availability probe and argv; this base owns everything else.

    Frames leave ffmpeg as NV12 (the vf chain ends with format=nv12), so no
    colourspace work runs on the CPU: YUV→RGB happens in the detector's graph
    on the GPU, or in a small downstream cv2 call for crops. It also halves the
    pipe transfer against RGB (1.5 vs 3 bytes/pixel)."""

    # ---------- subclass hooks ----------

    @classmethod
    @abstractmethod
    def is_available(cls) -> bool:
        """Probe: ffmpeg on PATH and built with this backend's hw decoders.
        Must NOT raise on missing hardware — return False."""

    @abstractmethod
    def _decoder_for_codec(self, codec: str) -> str | None:
        """Map an ffprobe codec name to the vendor hw decoder (e.g.
        'h264' → 'h264_qsv'), or None if this backend can't decode it."""

    @abstractmethod
    def _hwaccel_args(self, *, hw_decoder: str, options: dict[str, str]) -> list[str]:
        """The input options that put the decode on this backend's hardware,
        `-c:v` included; they go right before `-i`."""

    @abstractmethod
    def _scale_filters(self, out_w: int, out_h: int) -> list[str]:
        """The filters that resize on the hardware and bring the frame to host
        memory, e.g. ['scale_cuda=WxH', 'hwdownload']."""

    # ---------- shared machinery ----------

    def __init__(self) -> None:
        self._config: DecoderConfig | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task | None = None
        self._out_w: int = 0
        self._out_h: int = 0
        self._frame_bytes: int = 0
        self._frame_times: asyncio.Queue[tuple[int, int]] = asyncio.Queue()
        self._decoding: bool = False

    async def open(self, config: DecoderConfig) -> None:
        self._config = config
        self._decoding = False
        self._frame_times = asyncio.Queue()
        options = dict(config.options or {})

        codec, in_w, in_h = await ffprobe_stream(config.url, options)
        hw_decoder = self._decoder_for_codec(codec)
        if hw_decoder is None:
            raise RuntimeError(f"{self.capabilities.name}: no hardware decoder for codec {codec!r}")

        out_w, out_h = scaled_dims(in_w, in_h, config.max_edge)
        self._out_w = out_w
        self._out_h = out_h
        if out_w % 2 or out_h % 2:
            raise RuntimeError(f"NV12 needs even dimensions; got {out_w}x{out_h}")
        self._frame_bytes = out_w * out_h * 3 // 2

        args = self._build_ffmpeg_args(
            url=config.url,
            hw_decoder=hw_decoder,
            options=options,
            target_fps=config.target_fps,
            out_w=out_w,
            out_h=out_h,
        )

        # limit= sets the StreamReader internal buffer. Default 64 KiB causes
        # many small reads for multi-MiB frames; 16 MiB keeps reads near-zero-copy.
        self._proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
        )
        self._stderr_task = spawn(
            self._drain_stderr(),
            name=f"{self.capabilities.name}-stderr-{mask_credentials(config.url)}",
            log=log,
        )
        log.info(
            "%s opened: codec=%s decoder=%s in=%dx%d out=%dx%d target_fps=%d",
            self.capabilities.name,
            codec,
            hw_decoder,
            in_w,
            in_h,
            out_w,
            out_h,
            config.target_fps,
        )

    def _build_ffmpeg_args(
        self,
        *,
        url: str,
        hw_decoder: str,
        options: dict[str, str],
        target_fps: int,
        out_w: int,
        out_h: int,
    ) -> list[str]:
        """The whole argv, NV12 rawvideo on stdout. One place for every
        backend, so a frame's time means the same on all of them."""
        vf_chain = []
        if target_fps > 0:
            vf_chain.append(rate_filter(target_fps))
        # The time is read here, off the hardware frame, and not at the end:
        # scale_qsv re-stamps frames onto the camera's nominal frame grid (28 ms
        # off, measured on the N305). Everything after is one frame in, one
        # frame out, so the n-th line is still the n-th frame on stdout.
        vf_chain += ["settb=1/1000000", "showinfo=checksum=0"]
        vf_chain += self._scale_filters(out_w, out_h)
        vf_chain.append("format=nv12")
        return [
            "ffmpeg",
            "-hide_banner",
            # showinfo speaks at info level; it is how a frame's time leaves
            # ffmpeg, rawvideo having no room for one.
            "-loglevel",
            "info",
            "-nostats",
            # nobuffer + low probe size keeps RTSP DESCRIBE→first frame
            # latency at <1s instead of the default ~5s.
            "-fflags",
            "+nobuffer",
            "-probesize",
            "1000000",
            "-analyzeduration",
            "1000000",
            # Two filter threads per camera: several ffmpeg subprocesses
            # already contend for the CPU, so more would just add context
            # switching.
            "-filter_threads",
            "2",
            "-rtsp_transport",
            options.get("rtsp_transport", "tcp"),
            # See ffprobe_stream for the -stimeout → -timeout rename rationale.
            "-timeout",
            options.get("timeout") or options.get("stimeout") or "5000000",
            # A frame's time is the server's wall clock when its packet
            # arrived: the clock the recorder stamps segments with, so a time
            # taken from a frame finds that frame in the recording. -copyts
            # keeps it absolute instead of counted from the first packet.
            "-use_wallclock_as_timestamps",
            "1",
            "-copyts",
            *self._hwaccel_args(hw_decoder=hw_decoder, options=options),
            "-i",
            url,
            # -an drops audio at demuxer level — avoids depacketising AAC only
            # to discard it later. Cameras typically send audio over RTSP
            # whether we asked for it or not.
            "-an",
            "-vf",
            ",".join(vf_chain),
            # Frames leave as select kept them; the default would pad the
            # stream back to a constant rate with copies.
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "nv12",
            "pipe:1",
        ]

    async def _frame_time_ns(self, index: int) -> int:
        """When the packet of the `index`-th frame on stdout arrived. showinfo
        sees the frame before the pipe does, so its line is at most a turn of
        the stderr reader away; a frame without one has no time, and that ends
        the session rather than stamping a guess."""
        try:
            n, pts_us = await asyncio.wait_for(self._frame_times.get(), timeout=_FRAME_TIME_WAIT_S)
        except TimeoutError:
            raise RuntimeError(f"FFmpeg did not report the time of frame {index}") from None
        if n != index:
            raise RuntimeError(f"FFmpeg reported the time of frame {n}, expected frame {index}")
        return pts_us * 1000

    async def frames(
        self,
        stop: asyncio.Event,
    ) -> AsyncIterator[tuple[np.ndarray, int]]:
        if self._proc is None or self._config is None:
            raise RuntimeError("open() must be called before frames()")
        proc = self._proc
        stdout = proc.stdout
        if stdout is None:
            raise RuntimeError("ffmpeg was started without a stdout pipe")
        out_w, out_h = self._out_w, self._out_h
        frame_bytes = self._frame_bytes
        index = 0

        frame_deadline = time.monotonic() + 60.0
        while not stop.is_set():
            if proc.returncode is not None:
                # ffmpeg exited (EOF, RTSP timeout, decode error). Let the
                # worker's outer reconnect loop reopen us.
                return
            try:
                # Timeout serves two purposes: respond to stop within a bounded
                # interval, and detect a wedged ffmpeg (network stall) without
                # leaking the task. 5s is well over the worst-case frame interval.
                buf = await asyncio.wait_for(
                    stdout.readexactly(frame_bytes),
                    timeout=min(5.0, max(0.001, frame_deadline - time.monotonic())),
                )
            except TimeoutError:
                if stop.is_set():
                    return
                if time.monotonic() >= frame_deadline:
                    raise RuntimeError("FFmpeg stopped producing decoded frames") from None
                continue
            except asyncio.IncompleteReadError:
                # ffmpeg closed stdout — EOF or process died.
                return

            # np.frombuffer returns a view; the StreamReader recycles the bytes
            # once we yield control. .copy() detaches so the shm ring / publisher
            # can hold the array without racing the next read.
            # NV12 is (H + H/2, W) uint8 flat; Y plane first, UV second.
            self._decoding = True
            frame_deadline = time.monotonic() + 10.0
            array = np.frombuffer(buf, dtype=np.uint8).reshape(out_h + out_h // 2, out_w).copy()
            yield array, await self._frame_time_ns(index)
            index += 1

    async def _drain_stderr(self) -> None:
        """Read ffmpeg's stderr line-by-line so the pipe buffer never fills
        (which would deadlock the producer). Surfaces decoder errors to our
        log — useful when a camera flips codec or drops keyframes."""
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    return
                msg = line.decode(errors="replace").rstrip()
                if not msg:
                    continue
                if "Parsed_showinfo" in msg:
                    if m := _SHOWINFO_FRAME_RE.search(msg):
                        self._frame_times.put_nowait((int(m.group(1)), int(m.group(2))))
                    continue
                lowered = msg.lower()
                if not self._decoding and any(m in lowered for m in _JOINED_MID_GOP):
                    log.debug("ffmpeg: %s", msg)
                elif "error" in lowered or "fatal" in lowered:
                    log.warning("ffmpeg: %s", msg)
                else:
                    log.debug("ffmpeg: %s", msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("ffmpeg stderr drain failed")

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
        stderr_task = self._stderr_task
        self._stderr_task = None
        if stderr_task is not None:
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await stderr_task
