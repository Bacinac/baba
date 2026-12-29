"""Per-camera recording worker. Spawns one ffmpeg subprocess and watches its
output directory for new closed segments to index in the DB."""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import logging
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
from baba_core import mask_credentials
from baba_core.paths import MediaLayout
from home_core.tasks import spawn

from baba_recorder.config import CameraSpec, RecorderConfig

log = logging.getLogger(__name__)

# A session's first packet can leave the parser without the wall-clock stamp:
# with no PTS (the muxer warns it "will stop working"), or with neither
# timestamp, which ffmpeg 6.1 then counts from zero. A first packet at zero
# ahead of wall-clock ones made the mp4 muxer squeeze the whole first segment
# into a tenth of a second (seen 11.12 on every camera). Such a packet is put
# one tick ahead of the packet after it, which arrived within a frame of it.
_WALL_DTS = r"if(lt(DTS*TB\,1e9)\,NEXT_DTS-1\,DTS)"
_REPAIR_TS = rf"setts=pts=if(lt(PTS*TB\,1e9)\,{_WALL_DTS}\,PTS):dts={_WALL_DTS}"


# Match the strftime pattern we hand to ffmpeg: 2026-05-14_14-30-00.mp4
_SEGMENT_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})\.mp4$")
# Wall-clock stamping (see the ffmpeg command) gives frames that arrive in one
# TCP read the same tick; the muxer moves each one a tick past the last and says
# so, and the next frame of the burst is then behind the tick the muxer made up.
# That is the design working. A timestamp that runs back past the burst is not.
_NON_MONOTONIC_DTS_RE = re.compile(
    r"Non-monotonic DTS .*previous: (\d+), current: (\d+); changing to (\d+)"
)
# Probing reads the first frames of a session in one burst, so the next frame's
# arrival looks like a jump of a thousand frame times. It says nothing about
# the camera.
_PROBE_DISCONTINUITY_RE = re.compile(r"DTS discontinuity in stream \d+: packet \d+ with DTS")
# The segment muxer names each file's first packet as it opens the file. With
# wall-clock stamping and -copyts that PTS is when the segment's first frame
# arrived, counted in the muxer's ticks.
_SEGMENT_START_RE = re.compile(r"segment:'([^']+)' starts with packet stream:\d+ pts:(\d+) ")
# A first-frame time this far from the clock on the wall is not one.
_SEGMENT_START_SANE_S = 300.0
# ffmpeg tags each line with its level (`-loglevel level+verbose`); these are
# the ones it would have printed at the `warning` level.
_LOUD_LEVELS = ("[warning]", "[error]", "[fatal]", "[panic]")
# How long ffprobe may take over a failed writer's last file. Five seconds was
# passed by a healthy probe on a machine at load 90.
_TAIL_PROBE_TIMEOUT_S = 30


def _parse_segment_started_at(name: str) -> datetime | None:
    m = _SEGMENT_FILE_RE.match(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d_%H-%M-%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def _list_segment_names(out_dir: Path) -> list[str]:
    """Segment file names in `out_dir`, oldest first. Names only, no stat: a
    camera keeps over ten thousand segments, and a stat of each on every pass
    made the recorder the most expensive container in the stack. The names are
    fixed-width timestamps, so their sort is their chronological order."""
    try:
        with os.scandir(out_dir) as entries:
            return sorted(e.name for e in entries if _SEGMENT_FILE_RE.match(e.name))
    except FileNotFoundError:
        return []


def _stat_segments(out_dir: Path, names: list[str]) -> dict[str, tuple[float, int]]:
    """(mtime, size) of each named segment; one that vanished is left out."""
    out: dict[str, tuple[float, int]] = {}
    for name in names:
        try:
            st = (out_dir / name).stat()
        except FileNotFoundError:
            continue
        out[name] = (st.st_mtime, st.st_size)
    return out


def newest_segment_mtime(out_dir: Path) -> float | None:
    """When ffmpeg last wrote to this camera's directory, read off the disk.
    The newest file is the one being written; the one before it covers a
    rollover racing the listing."""
    names = _list_segment_names(out_dir)
    stats = _stat_segments(out_dir, names[-2:])
    return max((mtime for mtime, _size in stats.values()), default=None)


_UPSERT_SEGMENTS = """
    INSERT INTO recordings
        (camera_id, started_at, ended_at, duration_s, path, size_bytes, codec)
    SELECT $1::uuid, t.started_at, t.ended_at, t.duration_s, t.path, t.size_bytes, $7::text
      FROM unnest($2::timestamptz[], $3::timestamptz[], $4::float8[], $5::text[], $6::int8[])
           AS t(started_at, ended_at, duration_s, path, size_bytes)
    ON CONFLICT (path) DO UPDATE
    SET ended_at   = COALESCE(EXCLUDED.ended_at,   recordings.ended_at),
        duration_s = COALESCE(
            EXTRACT(EPOCH FROM EXCLUDED.ended_at - recordings.started_at)::float8,
            recordings.duration_s),
        size_bytes = COALESCE(EXCLUDED.size_bytes, recordings.size_bytes),
        codec      = COALESCE(EXCLUDED.codec,      recordings.codec)
"""


class CameraRecorder:
    def __init__(self, spec: CameraSpec, config: RecorderConfig, pool: asyncpg.Pool) -> None:
        self._spec = spec
        self._config = config
        self._pool = pool
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        # Cached video codec name (e.g. "h264", "hevc") for this camera's
        # current ffmpeg session. Set lazily by probing the first closed
        # segment via ffprobe — we record `-c copy` so the codec mirrors
        # whatever the RTSP source advertises, which varies per vendor.
        # Reset on each new _record_session so a camera config swap (e.g.
        # the camera switched to its substream) re-probes.
        self._probed_codec: str | None = None
        # What that same probe saw of the picture.
        self._probed_size: tuple[int, int] | None = None
        # When the current ffmpeg started, so a probe can tell this session's
        # output from what retention happens to have kept.
        self._session_started_at: datetime | None = None
        # When the first frame of each segment this session opened arrived,
        # by file name, as ffmpeg reported it.
        self._first_frame_at: dict[str, datetime] = {}
        self._packet_end: dict[str, datetime] = {}
        self._warned_no_first_frame = False
        # Newest segment name the index holds closed ("" for none); None until
        # the cold-start pass has reconciled the directory with the table.
        self._indexed_through: str | None = None
        # Wall-clock start of the last index pass that succeeded.
        self._index_ok_at: float = time.time()

    @property
    def spec(self) -> CameraSpec:
        return self._spec

    def start(self) -> None:
        if self._task is not None:
            return
        self._task = spawn(self._run(), name=f"recorder-{self._spec.slug}", log=log)

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=15)
            except TimeoutError:
                log.warning("recorder %s did not stop in 15s; cancelling", self._spec.slug)
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
            self._task = None

    async def _run(self) -> None:
        out_dir = MediaLayout(self._config.media_path).camera_segments(self._spec.slug)
        log.info(
            "recorder starting: camera=%s rtsp=%s segment=%ds out=%s",
            self._spec.slug,
            mask_credentials(self._spec.stream_url),
            self._config.segment_seconds,
            out_dir,
        )

        backoff = 1.0
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(out_dir.mkdir, parents=True, exist_ok=True)
                await self._record_session(out_dir)
                # ffmpeg exited cleanly — unusual but treat as restart.
                log.info("ffmpeg exited cleanly for %s, restarting", self._spec.slug)
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("recorder session crashed for %s", self._spec.slug)
            if self._stop.is_set():
                break
            sleep_for = min(backoff, 30.0)
            log.info("recorder %s sleeping %.1fs before reconnect", self._spec.slug, sleep_for)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=sleep_for)
            backoff *= 2

        log.info("recorder stopped: camera=%s", self._spec.slug)

    async def _probe_codec(self, sample_file: Path) -> str | None:
        """Run ffprobe on a closed segment and return the video codec name.
        Returns None on failure — caller falls back to NULL in DB so a
        later pass can fix it. Caches the result for the rest of the
        session via self._probed_codec."""
        if self._probed_codec is not None:
            return self._probed_codec
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            # Dimensions ride along at no cost — it is the same call.
            "-show_entries",
            "stream=codec_name,width,height",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(sample_file),
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        except (TimeoutError, FileNotFoundError, OSError) as e:
            log.warning("recorder %s: ffprobe failed: %s", self._spec.slug, e)
            return None
        if proc.returncode != 0:
            log.warning(
                "recorder %s: ffprobe exit %d: %s",
                self._spec.slug,
                proc.returncode,
                stderr.decode(errors="replace").strip(),
            )
            return None
        fields = stdout.decode(errors="replace").split()
        codec = fields[0].strip().lower() if fields else None
        try:
            self._probed_size = (int(fields[1]), int(fields[2]))
        except IndexError, ValueError:
            self._probed_size = None
        if codec:
            log.info(
                "recorder %s: probed codec=%s size=%s",
                self._spec.slug,
                codec,
                "x".join(map(str, self._probed_size)) if self._probed_size else "?",
            )
            self._probed_codec = codec
        return codec

    async def _note_size(self) -> None:
        """Write down the picture this camera's stream carries; the plate
        reader maps its zones onto recordings by it."""
        if self._probed_size is None:
            return
        width, height = self._probed_size
        await self._pool.execute(
            """
            UPDATE cameras SET stream_width = $2, stream_height = $3
             WHERE id = $1::uuid
               AND (stream_width IS DISTINCT FROM $2 OR stream_height IS DISTINCT FROM $3)
            """,
            self._spec.id,
            width,
            height,
        )

    async def _record_session(self, out_dir: Path) -> None:
        # ffmpeg writes one file per segment; strftime puts the start time in
        # the filename so we can both index by name and offer it as a useful
        # default sort. -c copy means no transcode — keep source bytes.
        # Reset codec cache: the camera config may have changed between
        # sessions (operator edited stream_url), so don't carry a stale value.
        self._probed_codec = None
        self._probed_size = None
        self._session_started_at = datetime.now(UTC)
        self._warned_no_first_frame = False
        cmd = [
            "ffmpeg",
            "-hide_banner",
            # The segment muxer reports each segment's first packet at
            # `verbose`; the level tag lets _forward_stderr keep everything
            # below `warning` out of the log.
            "-loglevel",
            "level+verbose",
            "-nostats",
            "-rtsp_transport",
            "tcp",
            # Socket I/O timeout: a stalled stream makes ffmpeg exit (the run
            # loop then reconnects) instead of blocking on a read forever. The
            # rtsp demuxer's own option is `-timeout` (µs); `-rw_timeout` is a
            # generic AVIO option the rtsp demuxer rejects outright ("Option
            # rw_timeout not found"), so it must not be used for an rtsp input.
            "-timeout",
            str(self._config.rtsp_timeout_us),
            # Stamp frames with the server clock at receipt instead of the
            # camera's RTSP timestamps. Some cameras stamp garbage: with
            # `-c copy` the lie is copied verbatim and the segment's moov
            # declares a fraction of its real timeline (measured on cabin:
            # 65 MB / 5 min of media declaring 0.36 s — every seek beyond
            # that cuts nothing). Arrival time over TCP tracks the frame
            # rate closely, and the recording timeline should be the
            # server's wall clock anyway — it is what segments are indexed
            # and windowed by.
            "-use_wallclock_as_timestamps",
            "1",
            # Nothing here decodes but the probe, and on a stream that is
            # already running it lands mid-GOP: every frame before the next
            # keyframe is a decode error about a picture it never had.
            "-skip_frame",
            "nokey",
            # Keep the wall-clock stamps absolute up to the muxer, which then
            # reports when each segment's first frame arrived. The file's name
            # only holds the second the muxer opened it in. Inside the file
            # timestamps still start at zero (-reset_timestamps).
            "-copyts",
            "-i",
            self._spec.stream_url,
            "-c",
            "copy",
            "-an",  # drop audio for now
            "-bsf:v",
            _REPAIR_TS,
            "-f",
            "segment",
            "-segment_time",
            str(self._config.segment_seconds),
            # Cut on wall-clock boundaries (e.g. 00:00, 00:05, 00:10) rather
            # than X seconds after start. The first segment is short by
            # design — it ends at the next clock boundary; every subsequent
            # one is full-length.
            "-segment_atclocktime",
            "1",
            "-segment_format",
            "mp4",
            "-segment_format_options",
            "movflags=+faststart+empty_moov",
            "-segment_list_type",
            "csv",
            "-segment_list",
            "pipe:1",
            "-reset_timestamps",
            "1",
            "-strftime",
            "1",
            str(out_dir / "%Y-%m-%d_%H-%M-%S.mp4"),
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        # Background tasks while ffmpeg runs: an indexer that scans the
        # output dir periodically and a stderr forwarder for diagnostics.
        indexer = spawn(self._index_loop(out_dir), name=f"index-{self._spec.slug}", log=log)
        stderr_fwd = spawn(self._forward_stderr(proc), name=f"stderr-{self._spec.slug}", log=log)
        ends = spawn(self._read_packet_ends(proc), name=f"ends-{self._spec.slug}", log=log)

        # Wait for either ffmpeg to exit or stop to be requested.
        wait_proc = spawn(proc.wait(), name=f"ffmpeg-exit-{self._spec.slug}", log=log)
        wait_stop = spawn(self._stop.wait(), name=f"stop-{self._spec.slug}", log=log)
        try:
            done, _ = await asyncio.wait(
                {wait_proc, wait_stop}, return_when=asyncio.FIRST_COMPLETED
            )
            if wait_stop in done:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=10)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=10)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            for t in (wait_proc, wait_stop):
                if not t.done():
                    t.cancel()
            indexer.cancel()
            for t in (indexer, stderr_fwd, ends):
                with contextlib.suppress(asyncio.CancelledError):
                    await t

            if proc.returncode != 0:
                await self._discard_failed_tail(out_dir)
            # One final index pass so the last closed segment lands in DB.
            await self._index_once(out_dir, also_close_pending=True)

        if proc.returncode != 0 and not self._stop.is_set():
            raise RuntimeError(f"recording writer exited with status {proc.returncode}")

    async def _read_packet_ends(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        async for line in proc.stdout:
            try:
                # With -copyts the first CSV start is zero, but every end is
                # absolute, even when the file closes after an RTSP timeout.
                name, _, end = line.decode().strip().rsplit(",", 2)
                self._packet_end[os.path.basename(name)] = datetime.fromtimestamp(
                    float(end), tz=UTC
                )
            except ValueError, OverflowError, OSError:
                log.exception("invalid segment end for %s: %r", self._spec.slug, line)

    async def _discard_failed_tail(self, out_dir: Path) -> None:
        names = await asyncio.to_thread(_list_segment_names, out_dir)
        if not names or self._session_started_at is None:
            return
        if names[-1] < self._session_started_at.strftime("%Y-%m-%d_%H-%M-%S"):
            return
        path = out_dir / names[-1]
        stats = await asyncio.to_thread(_stat_segments, out_dir, names[-1:])
        if names[-1] not in stats:
            return
        _mtime, size = stats[names[-1]]
        if size:
            proc = await asyncio.create_subprocess_exec(
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "csv=p=0",
                str(path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=_TAIL_PROBE_TIMEOUT_S
                )
            except TimeoutError:
                # A probe that did not answer has proved nothing about the
                # file, and on a stalled disk it is the disk that is slow.
                # Footage is deleted only on ffprobe's own word.
                proc.kill()
                await proc.wait()
                log.error(
                    "recording tail not validated within %d s after writer failure, kept: %s",
                    _TAIL_PROBE_TIMEOUT_S,
                    path,
                )
                return
            except BaseException:
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()
                raise
            if proc.returncode == 0:
                return
            diagnostic = stderr.decode(errors="replace").strip()
            if not any(
                reason in diagnostic
                for reason in (
                    "moov atom not found",
                    "Invalid data found when processing input",
                )
            ):
                raise RuntimeError(f"failed recording tail validation failed: {diagnostic}")
        await asyncio.to_thread(path.unlink, missing_ok=True)
        rel = MediaLayout.rel_camera_segments(self._spec.slug) + path.name
        await self._pool.execute("DELETE FROM recordings WHERE path = $1", rel)
        log.error("discarded unreadable recording segment after writer failure: %s", path)

    async def _forward_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        burst: tuple[int, int] | None = None
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode(errors="replace").rstrip()
            if not text:
                continue
            if m := _SEGMENT_START_RE.search(text):
                self._note_first_frame(m.group(1), int(m.group(2)))
                continue
            if not any(tag in text for tag in _LOUD_LEVELS):
                continue
            level = logging.WARNING
            if m := _NON_MONOTONIC_DTS_RE.search(text):
                previous, current, assigned = map(int, m.groups())
                if burst and previous == burst[1] and current >= burst[0]:
                    burst = (burst[0], assigned)
                    level = logging.DEBUG
                elif previous == current:
                    burst = (current, assigned)
                    level = logging.DEBUG
                else:
                    burst = None
            elif _PROBE_DISCONTINUITY_RE.search(text):
                level = logging.DEBUG
            log.log(level, "[ffmpeg %s] %s", self._spec.slug, text)

    def _note_first_frame(self, path: str, pts: int) -> None:
        # The muxer's tick is a whole number per second that differs with the
        # ffmpeg version and the stream (90000 on 7.x, 12800 on 6.1 at 25 fps),
        # and the line prints it nowhere; its seconds are printed to six
        # digits on 6.x. Counted since the epoch, the tick is the one that
        # puts this packet at now: the next candidate is hours away.
        now = time.time()
        hz = round(pts / now)
        arrived = pts / hz if hz > 0 else 0.0
        if abs(arrived - now) > _SEGMENT_START_SANE_S:
            log.error(
                "recorder %s: segment %s reported a first packet at pts %d, which is not "
                "the wall clock; it is indexed by its file name",
                self._spec.slug,
                path,
                pts,
            )
            return
        self._first_frame_at[os.path.basename(path)] = datetime.fromtimestamp(arrived, tz=UTC)

    def _segment_started_at(self, name: str) -> datetime | None:
        """When the segment's first frame arrived; for a file no ffmpeg of this
        process reported, the second in its name."""
        return self._first_frame_at.get(name) or _parse_segment_started_at(name)

    def _first_frame_pending(self, name: str, *, is_open: bool) -> bool:
        """Whether a segment of this session still waits for ffmpeg to say when
        its first frame arrived. Only the open one waits: a closed one that was
        never reported is indexed by its name, and that is said once."""
        if self._session_started_at is None or name in self._first_frame_at:
            return False
        if name < self._session_started_at.strftime("%Y-%m-%d_%H-%M-%S"):
            return False
        if is_open:
            return True
        if not self._warned_no_first_frame:
            self._warned_no_first_frame = True
            log.error(
                "recorder %s: ffmpeg did not report when the first frame of %s arrived; "
                "this session's segments are indexed by file name, up to a second off",
                self._spec.slug,
                name,
            )
        return False

    def _segment_end(self, name: str, started_at: datetime, mtime: float) -> datetime:
        end = self._packet_end.get(name)
        if end is not None:
            if end > started_at:
                return end
            log.error("invalid packet end %s for %s starting at %s", end, name, started_at)
        return datetime.fromtimestamp(mtime, tz=UTC)

    def _forget_segment_times(self, *, before: str) -> None:
        for times in (self._first_frame_at, self._packet_end):
            for name in [n for n in times if n < before]:
                del times[name]

    async def _index_loop(self, out_dir: Path) -> None:
        try:
            while True:
                await asyncio.sleep(self._config.poll_seconds)
                try:
                    await self._index_once(out_dir, also_close_pending=False)
                except Exception:
                    log.exception("index pass failed for %s", self._spec.slug)
        except asyncio.CancelledError:
            return

    def index_lag(self, newest_on_disk: float | None) -> float:
        """Seconds of written video the index has not seen yet."""
        if newest_on_disk is None:
            return 0.0
        return max(0.0, newest_on_disk - self._index_ok_at)

    async def _closed_paths(self) -> set[str]:
        rows = await self._pool.fetch(
            "SELECT path FROM recordings WHERE camera_id = $1::uuid AND ended_at IS NOT NULL",
            self._spec.id,
        )
        return {r["path"] for r in rows}

    async def _pass_indices(
        self,
        names: list[str],
        rel_dir: str,
        *,
        also_close_pending: bool,
    ) -> list[int]:
        """Which of `names` one index pass reads: see _index_once."""
        last_idx = len(names) - 1
        tail = {max(0, last_idx - 1), last_idx}
        if self._indexed_through is not None:
            wanted = set(range(bisect.bisect_right(names, self._indexed_through), len(names)))
        elif also_close_pending:
            wanted = set()
        else:
            closed = await self._closed_paths()
            wanted = {i for i, n in enumerate(names) if rel_dir + n not in closed}
        return sorted(wanted | tail)

    async def _index_once(self, out_dir: Path, *, also_close_pending: bool) -> None:
        """Bring the index up to the directory. The segment ffmpeg is writing
        goes in with ended_at NULL so events during it can link to it; it is
        closed the first time its successor shows up, or by the session's last
        pass (`also_close_pending`), which closes the newest file too.

        A segment starts when its first frame arrived, which ffmpeg reports
        as it opens the file; the open segment waits for that report, and a
        row's `started_at` is written once and never moved.

        Steady state touches only the names past `_indexed_through` and the
        trailing two (the open one, whose size moves, and the one before it,
        which needs `ended_at` once its successor appears). The cold-start
        pass reconciles the whole directory against the table, but stats and
        writes only what the table does not already hold closed. The session's
        last pass never does that: it runs before the reconnect and inside the
        stop deadline, and a pass over every file there was the recording gap."""
        started = time.time()
        rel_dir = MediaLayout.rel_camera_segments(self._spec.slug)
        names = await asyncio.to_thread(_list_segment_names, out_dir)
        if not names:
            self._index_ok_at = started
            return
        last_idx = len(names) - 1

        # Probe from the newest closed segment THIS SESSION wrote. The open one
        # may have a torn moov atom and ffprobe can hang on it; the oldest in
        # the directory is whatever survived retention, possibly another stream.
        if self._probed_codec is None and self._session_started_at is not None:
            session_name = self._session_started_at.strftime("%Y-%m-%d_%H-%M-%S")
            mine = [n for n in names[:last_idx] if n >= session_name]
            if mine:
                await self._probe_codec(out_dir / mine[-1])
                await self._note_size()

        indices = await self._pass_indices(names, rel_dir, also_close_pending=also_close_pending)
        stats = await asyncio.to_thread(_stat_segments, out_dir, [names[i] for i in indices])

        started_ats: list[datetime] = []
        ended_ats: list[datetime | None] = []
        durations: list[float | None] = []
        paths: list[str] = []
        sizes: list[int | None] = []
        for i in indices:
            name = names[i]
            started_at = self._segment_started_at(name)
            if started_at is None or name not in stats:
                continue
            mtime_s, size = stats[name]
            is_open = i == last_idx and not also_close_pending
            if size == 0:
                if not is_open:
                    log.warning("ignoring empty recording segment: %s", out_dir / name)
                continue
            if self._first_frame_pending(name, is_open=is_open):
                continue
            if is_open:
                ended_at = None
                duration_s = None
                size_bytes = None
            else:
                ended_at = self._segment_end(name, started_at, mtime_s)
                if i < last_idx and (nxt := self._segment_started_at(names[i + 1])) is not None:
                    ended_at = min(ended_at, nxt)
                duration_s = (ended_at - started_at).total_seconds()
                size_bytes = size
            started_ats.append(started_at)
            ended_ats.append(ended_at)
            durations.append(duration_s)
            paths.append(rel_dir + name)
            sizes.append(size_bytes)

        if paths:
            try:
                await self._pool.execute(
                    _UPSERT_SEGMENTS,
                    self._spec.id,
                    started_ats,
                    ended_ats,
                    durations,
                    paths,
                    sizes,
                    self._probed_codec,
                )
            except asyncpg.exceptions.ForeignKeyViolationError:
                log.debug(
                    "recorder %s: camera deleted during finalize, skipping segment index",
                    self._spec.slug,
                )
                return

        if self._indexed_through is not None or not also_close_pending:
            # The newest name written closed; the open one stays wanted until
            # a pass closes it, so a failed closing pass is caught up later.
            closed_through = last_idx if also_close_pending else last_idx - 1
            self._indexed_through = names[closed_through] if closed_through >= 0 else ""
            self._forget_segment_times(before=names[max(0, last_idx - 1)])
        self._index_ok_at = started
