"""Read a face again from the recording, at the size it was actually filmed.

Faces are embedded off the SHM ring, and the ring is downscaled: patio records
3040x1368 and carries 1280, so 2.38x of the picture is gone before anything
looks at it. Measured on 31.08, the operator standing on the patio looking
straight into the camera for fifteen seconds — the best face the ring could
offer was 57.9 px, under the floor, and the system said nothing. The same
moment cut from the segment is 124 x 146 px and matches his enrolled
photographs at 0.242, with the next person 0.614 behind.

That is not a threshold problem and no threshold fixes it. It is the same
lesson plate reading already learned: the answer is in the recording, and the
ring is a preview of it.

Two readers share the one way of finding that moment in the recording:

* LIVE (`LiveNativeFaces`): a person sample whose ring face is too small to
  name anybody is read again from the segment still being written, seconds
  later, while the track is on screen. The live matcher picks the larger face
  up on its next probe, so the name reaches `baba.state` during the visit and
  not after it. Measured 10.12 on Ivo's patio tracks: the ring's own faces
  were 32-69 px and never named him; the recording's were 73-106 px and named
  him at 0.586-0.743 with the next person 0.08-0.18 behind.
* AFTER THE FACT (`NativeFaceReader`): a finalized track whose faces all stayed
  under the floor has its best few re-read, minutes later, with nothing
  waiting on it. The resweep names it from curated evidence on its next pass.

Neither decides who anybody is: both only put a bigger face on a sample.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from baba_core.face import (
    FACE_ID_MIN_PX,
    FRONTALITY_MAX,
    align_face,
    frontality_residual,
    set_canonical_face,
)
from baba_core.native import run_native
from baba_core.paths import FACE_CROPS, MediaLayout
from baba_core.recordings import covers_until_sql

log = logging.getLogger(__name__)

# Nothing is waiting on the after-the-fact pass, so it runs rarely and takes a
# small bite.
_INTERVAL_S = 120.0
_TRACKS_PER_PASS = 12

# Per track, the best few samples by the detector's own score. One frame is
# usually enough, but the top-scoring crop is not always the one that embeds
# best — the same reason finalize takes a MIN over several.
_SAMPLES_PER_TRACK = 3

# How much room around the person box the crop takes. The detector needs the
# head, and a box drawn on a downscaled frame is not exact.
_PAD = 0.15

# Where in the recording the ring's frame lies. A sample's `captured_at` is
# when its frame's packet arrived, on the clock the recorder starts its
# segments by, so the frame sits where `captured_at` says to within a frame
# (measured 11.12: median 0.000 s, -0.004 to +0.007). Footage from before that
# holds it 1.43-1.98 s EARLIER than `captured_at` says (publish time against a
# segment start taken from the file's name), and tracks of that footage are
# still read, so the cold window reaches back that far. The window is searched
# for the frame whose person region looks like the ring's crop, and each
# camera's window narrows to where that frame has been found.
_WINDOW_COLD = (-3.0, 0.5)
_WINDOW_HALF = 0.6
_LAG_KEPT = 9
_LAG_NEEDED = 3
# A match counts as found, and teaches the window, only when it stands out:
# the best frame is this much closer to the ring's crop than the window's
# median frame. Measured: 11-18 against medians of 37-70.
_LAG_DISTINCT = 0.6
# Both sides of the comparison are shrunk to this long edge first; the person
# region only has to be told apart from its neighbours a frame or two away.
_REF_EDGE = 48
# The detector looks at the best few aligned frames, not only the best: a
# blink or a head dip one frame off still holds the face the next one shows.
_ALIGNED_TRIES = 3
# Without a ring crop to align to (its JPEG is gone), every third frame.
_STRIDE_UNALIGNED = 3

# Live reading: what one track may cost. A track stops being read once it has
# this many faces of naming size — the live matcher takes the MIN over them,
# and more of the same face adds nothing. Between two reads of one track at
# least this long, and only one read of it waits at a time.
_LIVE_FACES_PER_TRACK = 3
_LIVE_MIN_GAP_S = 1.0
# A read that cannot start within this long of its sample is no longer live;
# the after-the-fact pass still gets the track.
_LIVE_STALE_S = 12.0
_LIVE_QUEUE = 4
# The segment being written indexes a fragment before its data is all on disk,
# and a read into that tail decodes torn pictures ("partial file", invalid NAL
# units — seen 10.12 reading the newest second of the patio segment). The
# fragments are 1-3 s long, so the window has to end this far before the last
# frame the file claims.
_OPEN_TAIL_S = 3.0
# How long after the sample the recording usually holds its frame, and how
# often to look again when it does not yet.
_LIVE_SETTLE_S = 2.0
_LIVE_RETRY_S = 1.0
_LIVE_GC_S = 600.0

# Why a sample yielded nothing. The after-the-fact pass is one-shot per track —
# it stamps face_native_at whether it rescued anything or not — so a track
# that came out no more identifiable than it went in has to say WHICH of these
# it was. Without that the three cases that need three different answers all
# look the same from outside: the face genuinely was not there (optics, and no
# code fixes it), the footage had already rotated off the disk (retention), or
# the read itself failed (a defect). Measured 2026-09-09: patio re-read 114
# person tracks in seven days and made five of them identifiable, and the
# other 109 said nothing at all.
_NO_FILE = "segment file is gone"
_NO_OPEN = "segment would not open"
_NO_TIMEBASE = "segment reports no usable fps or size"
_NO_FRAME = "the frame would not read at that offset"
_NO_CROP = "the person box lands outside the frame"
_NO_FACE = "no face anywhere in the window around the sample"
_NO_GAIN = "the recording held no more of the face than the ring did"
_NO_SEGMENT = "no recording covers the sample"
# Live only: the segment being written has not reached the sample's window.
_NOT_YET = "the recording has not reached the sample yet"


@dataclass(slots=True, frozen=True)
class NativeFace:
    vector: np.ndarray
    aligned: np.ndarray
    px: float
    score: float
    frontality: float | None
    # Whether the detector still finds a face once the crop is warped onto the
    # template (migration 099).
    realigned: bool


@dataclass(slots=True)
class Window:
    """Frames cut from a segment around a sample, best-aligned first."""

    crops: list[np.ndarray]
    # Seconds from the sample's claimed offset to the frame that matched the
    # ring's crop, when one stood out; None when nothing could be aligned.
    lag: float | None = None


class RecordingLag:
    """Per camera, where in its recording a sample's frame has been found."""

    def __init__(self) -> None:
        self._seen: dict[str, deque[float]] = {}

    def window(self, slug: str) -> tuple[float, float]:
        seen = self._seen.get(slug)
        if seen is None or len(seen) < _LAG_NEEDED:
            return _WINDOW_COLD
        mid = statistics.median(seen)
        return mid - _WINDOW_HALF, mid + _WINDOW_HALF

    def learn(self, slug: str, lag: float | None) -> None:
        if lag is not None:
            self._seen.setdefault(slug, deque(maxlen=_LAG_KEPT)).append(lag)


def ring_reference(crop: np.ndarray) -> np.ndarray:
    """The ring's view of a person, shrunk to what alignment compares. Taken
    at once: a crop sliced from the SHM ring is overwritten by the writer."""
    gray = crop if crop.ndim == 2 else cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    h, w = gray.shape[:2]
    k = _REF_EDGE / max(h, w)
    size = (max(4, round(w * k)), max(4, round(h * k)))
    return cv2.resize(gray, size, interpolation=cv2.INTER_AREA).astype(np.float32)


def _scale_of(width: float, height: float, ring_edge: int | None) -> float:
    """How much bigger the segment is than the frame the boxes were drawn on."""
    long_edge = max(width, height)
    if not ring_edge or ring_edge <= 0 or long_edge <= ring_edge:
        return 1.0
    return long_edge / float(ring_edge)


def _box(
    frame: np.ndarray, bbox: Any, scale: float, pad: float
) -> tuple[int, int, int, int] | None:
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = (float(v) * scale for v in bbox)
    pw, ph = (x2 - x1) * pad, (y2 - y1) * pad
    cx1, cy1 = max(0, int(x1 - pw)), max(0, int(y1 - ph))
    cx2, cy2 = min(w, int(x2 + pw)), min(h, int(y2 + ph))
    if cx2 - cx1 < 16 or cy2 - cy1 < 16:
        return None
    return cx1, cy1, cx2, cy2


def _unlike(frame: np.ndarray, box: tuple[int, int, int, int], ref: np.ndarray) -> float:
    """How far the person region of a recorded frame is from the ring's view."""
    x1, y1, x2, y2 = box
    region = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    region = cv2.resize(region, (ref.shape[1], ref.shape[0]), interpolation=cv2.INTER_AREA)
    return float(np.mean(np.abs(region.astype(np.float32) - ref)))


def read_window(
    path: Path,
    seg_start: datetime,
    at: datetime,
    bbox: Any,
    ring_edge: int | None,
    ref: np.ndarray | None,
    window: tuple[float, float],
    *,
    open_segment: bool = False,
) -> Window | str:
    """The person's crops around a sample's moment, cut from its segment, or
    the reason there are none. With the ring's crop in hand the frames come
    back closest-to-the-ring first; without it, every third frame in order.
    No face model runs here: this is the part that may take a while."""
    if not path.exists():
        return _NO_FILE
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return _NO_OPEN
    # Only the crops that may still be returned are kept: a cold window is
    # fifty frames of a 4 MP picture.
    cands: list[tuple[float, int, np.ndarray]] = []
    scores: list[float] = []
    read_any = False
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
        width = cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0.0
        height = cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0.0
        if fps <= 0 or width <= 0:
            return _NO_TIMEBASE
        claimed = (at - seg_start).total_seconds()
        first = max(0, round((claimed + window[0]) * fps))
        last = round((claimed + window[1]) * fps)
        if last < 0:
            return _NO_FRAME
        if open_segment and (cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0) <= last + _OPEN_TAIL_S * fps:
            return _NOT_YET
        scale = _scale_of(width, height, ring_edge)
        cap.set(cv2.CAP_PROP_POS_FRAMES, first)
        for n in range(first, last + 1):
            ok, frame = cap.read()
            if not ok:
                break
            read_any = True
            if ref is None and (n - first) % _STRIDE_UNALIGNED:
                continue
            tight = _box(frame, bbox, scale, 0.0)
            padded = _box(frame, bbox, scale, _PAD)
            if tight is None or padded is None:
                continue
            score = float(n) if ref is None else _unlike(frame, tight, ref)
            scores.append(score)
            if ref is not None and len(cands) >= _ALIGNED_TRIES and score >= cands[-1][0]:
                continue
            x1, y1, x2, y2 = padded
            cands.append((score, n, cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2RGB)))
            if ref is not None:
                cands.sort(key=lambda c: c[0])
                del cands[_ALIGNED_TRIES:]
    finally:
        cap.release()
    if not read_any:
        return _NOT_YET if open_segment else _NO_FRAME
    if not cands:
        return _NO_CROP
    if ref is None:
        return Window([c for _, _, c in cands])
    best, n_best = cands[0][0], cands[0][1]
    median = statistics.median(scores)
    lag = n_best / fps - claimed if len(scores) > 2 and best < _LAG_DISTINCT * median else None
    return Window([c for _, _, c in cands], lag)


def best_face(face_stack: Any, crops: list[np.ndarray]) -> NativeFace | str:
    """The largest face among the crops, embedded, or why there is none. The
    face models run here, so the caller holds the embedder's model lock."""
    best = None
    for rgb in crops:
        det = face_stack.detector.detect(rgb)
        if det is None:
            continue
        x1, y1, x2, y2 = det.bbox
        px = float(min(x2 - x1, y2 - y1))
        if best is None or px > best[1]:
            best = (rgb, px, det)
    if best is None:
        return _NO_FACE
    rgb, px, det = best
    aligned = align_face(rgb, det.landmarks)
    return NativeFace(
        face_stack.embedder.embed(aligned),
        aligned,
        px,
        float(det.score),
        frontality_residual(det.landmarks),
        face_stack.detector.detect(aligned) is not None,
    )


async def _file_face(
    pool: Any, crops_dir: Path, model_key: str, sample_id: Any, face: NativeFace
) -> None:
    rel = MediaLayout.rel(FACE_CROPS, f"{sample_id}.jpg")
    with contextlib.suppress(Exception):
        cv2.imwrite(
            str(crops_dir / f"{sample_id}.jpg"),
            cv2.cvtColor(face.aligned, cv2.COLOR_RGB2BGR),
            [cv2.IMWRITE_JPEG_QUALITY, 90],
        )
    await pool.execute(
        """
        UPDATE track_embedding_samples
           SET face_embedding = $2::vector, face_px = $3,
               face_score = $4, face_crop_path = $5,
               face_embedding_model = $6, face_frontality = $7,
               face_realigned = $8
         WHERE id = $1
        """,
        sample_id,
        _vec(face.vector),
        face.px,
        face.score,
        rel,
        model_key,
        face.frontality,
        face.realigned,
    )


class _Reader:
    """What both readers share: the models, the lock around them, the media."""

    def __init__(
        self,
        pool: Any,
        media_root: Path,
        face_stack: Any,
        face_model_key: str,
        face_crops_dir: Path,
        lock: asyncio.Lock,
        lag: RecordingLag,
    ) -> None:
        self._pool = pool
        self._media_root = media_root
        self._face = face_stack
        self._model_key = face_model_key
        self._crops_dir = face_crops_dir
        self._lock = lock
        self._lag = lag

    async def _read_face(
        self,
        slug: str,
        path: Path,
        seg_start: datetime,
        at: datetime,
        bbox: Any,
        ring_edge: int | None,
        ref: np.ndarray | None,
        *,
        open_segment: bool = False,
    ) -> NativeFace | str:
        """Decoding takes the better part of a second of CPU and runs outside
        the lock; only the face models, tens of milliseconds, run inside it.
        Holding the lock across the decode stopped the live path for as long
        as a whole re-read pass took, and the ring moved on meanwhile."""
        win = await run_native(
            read_window,
            path,
            seg_start,
            at,
            bbox,
            ring_edge,
            ref,
            self._lag.window(slug),
            open_segment=open_segment,
        )
        if isinstance(win, str):
            return win
        self._lag.learn(slug, win.lag)
        async with self._lock:
            return await run_native(best_face, self._face, win.crops)


class NativeFaceReader(_Reader):
    """Re-reads under-sized faces of finished tracks from their recordings."""

    async def _pending(self) -> list[Any]:
        """Person tracks that had a face and could not use it.

        No time bound: one whose footage is gone finds nothing, is marked as
        asked, and is never looked at again — so a window here would only be a
        second way of saying what the recordings already say. Newest first, so
        the backlog never delays what just happened.
        """
        return await self._pool.fetch(
            f"""
            SELECT t.id, c.slug, c.downscale_max_edge, t.face_px
            FROM tracks t JOIN cameras c ON c.id = t.camera_id
            WHERE t.class_id = 0
              AND t.face_native_at IS NULL
              AND t.face_embedding IS NOT NULL
              AND t.face_px < $1
            ORDER BY t.ended_at DESC
            LIMIT {_TRACKS_PER_PASS}
            """,  # noqa: S608
            FACE_ID_MIN_PX,
        )

    async def _samples(self, track_id: Any) -> list[Any]:
        return await self._pool.fetch(
            f"""
            SELECT s.id, s.captured_at, s.bbox, s.face_px, s.crop_path,
                   r.path, r.started_at
            FROM track_embedding_samples s
            JOIN recordings r ON r.camera_id = s.camera_id
                             AND r.started_at <= s.captured_at
                             AND {covers_until_sql("r.started_at", "r.ended_at")} > s.captured_at
            WHERE s.track_id = $1 AND s.face_embedding IS NOT NULL
            ORDER BY CASE WHEN s.face_realigned THEN 0
                          WHEN s.face_realigned IS NULL THEN 1
                          ELSE 2 END ASC,
                     COALESCE(s.face_frontality, 0) > $3 ASC,
                     s.face_score DESC NULLS LAST
            LIMIT $2
            """,  # noqa: S608
            track_id,
            _SAMPLES_PER_TRACK,
            FRONTALITY_MAX,
        )

    def _reference(self, crop_path: str | None) -> np.ndarray | None:
        """The ring's crop as the embedder saved it, to align against."""
        if not crop_path:
            return None
        img = cv2.imread(str(self._media_root / crop_path), cv2.IMREAD_GRAYSCALE)
        return None if img is None else ring_reference(img)

    async def _reread(self, track: Any) -> tuple[float | None, list[str]]:
        """Best face px this track can produce from its recordings, and — when
        that is nothing — what stood in the way of each sample."""
        best_px = None
        why: list[str] = []
        samples = await self._samples(track["id"])
        if not samples:
            why.append(_NO_SEGMENT)
        for s in samples:
            ref = await run_native(self._reference, s.get("crop_path"))
            got = await self._read_face(
                track["slug"],
                self._media_root / s["path"],
                s["started_at"],
                s["captured_at"],
                s["bbox"],
                track["downscale_max_edge"],
                ref,
            )
            if isinstance(got, str):
                why.append(got)
                continue
            if got.px <= (s["face_px"] or 0.0):
                why.append(_NO_GAIN)
                continue
            await _file_face(self._pool, self._crops_dir, self._model_key, s["id"], got)
            best_px = got.px if best_px is None else max(best_px, got.px)
        return best_px, why

    async def _tick(self) -> None:
        for track in await self._pending():
            try:
                best_px, why = await self._reread(track)
            except Exception:
                log.exception("native face re-read failed on track %s", track["id"])
                continue
            # Marked either way: a track whose recording is gone, or whose face
            # is no bigger there, must not be tried on every pass forever.
            await self._pool.execute(
                "UPDATE tracks SET face_native_at = now() WHERE id = $1",
                track["id"],
            )
            if best_px is None:
                # The one line that separates optics from retention from a
                # defect. It is also the only trace this track leaves: it is
                # now stamped, and will never be asked again.
                log.info(
                    "%s: face re-read rescued nothing — %s; the ring had %.0f px",
                    track["slug"],
                    "; ".join(dict.fromkeys(why)),
                    track["face_px"] or 0.0,
                )
                continue
            # The canonical face follows the best sample, so the identity
            # decision sees what the recording actually held.
            await set_canonical_face(self._pool, track["id"], self._model_key)
            log.info(
                "%s: face re-read from the recording — %.0f px against %.0f from the ring%s",
                track["slug"],
                best_px,
                track["face_px"] or 0.0,
                ", now identifiable" if best_px >= FACE_ID_MIN_PX else "",
            )

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self._tick()
            except Exception:
                log.exception("native face pass failed — continuing")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=_INTERVAL_S)


@dataclass(slots=True, frozen=True)
class LiveSample:
    """A person sample whose ring face was too small to name anybody."""

    slug: str
    camera_id: Any
    local_track_id: int
    sample_id: Any
    captured_at: datetime
    bbox: tuple[float, float, float, float]
    ring_edge: int
    ref: np.ndarray
    ring_px: float


@dataclass(slots=True)
class _LiveTrack:
    faces: int = 0
    last_offer: float = 0.0
    waiting: bool = False
    seen: float = field(default_factory=time.monotonic)


class LiveNativeFaces(_Reader):
    """Reads a live track's small face again from the segment being written."""

    def __init__(self, *args: Any, stats: Any = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._stats = stats
        self._queue: asyncio.Queue[LiveSample] = asyncio.Queue(maxsize=_LIVE_QUEUE)
        self._tracks: dict[tuple[str, int], _LiveTrack] = {}
        self._last_gc = time.monotonic()

    def _incr(self, name: str) -> None:
        if self._stats is not None:
            self._stats.incr(name)

    def offer(self, sample: LiveSample) -> bool:
        """Queue a sample for reading unless its track has enough faces, was
        read a moment ago or already waits. Never blocks the caller."""
        now = time.monotonic()
        self._gc(now)
        key = (sample.slug, sample.local_track_id)
        st = self._tracks.setdefault(key, _LiveTrack())
        st.seen = now
        if st.faces >= _LIVE_FACES_PER_TRACK or st.waiting or now - st.last_offer < _LIVE_MIN_GAP_S:
            return False
        try:
            self._queue.put_nowait(sample)
        except asyncio.QueueFull:
            self._incr("native_live_dropped")
            return False
        st.waiting, st.last_offer = True, now
        return True

    def _gc(self, now: float) -> None:
        if now - self._last_gc < 60.0:
            return
        self._last_gc = now
        for key in [k for k, st in self._tracks.items() if now - st.seen > _LIVE_GC_S]:
            del self._tracks[key]

    async def _segment(self, sample: LiveSample) -> Any:
        return await self._pool.fetchrow(
            f"""
            SELECT path, started_at, ended_at
            FROM recordings
            WHERE camera_id = $1 AND started_at <= $2
              AND {covers_until_sql()} > $2
            ORDER BY started_at DESC LIMIT 1
            """,  # noqa: S608
            sample.camera_id,
            sample.captured_at,
        )

    async def _read(self, sample: LiveSample) -> NativeFace | str:
        """Wait for the recording to reach the sample, then read it."""
        settle = sample.captured_at.timestamp() + _LIVE_SETTLE_S - time.time()
        if settle > 0:
            await asyncio.sleep(settle)
        while True:
            if time.time() - sample.captured_at.timestamp() > _LIVE_STALE_S:
                return _NOT_YET
            seg = await self._segment(sample)
            if seg is not None:
                got = await self._read_face(
                    sample.slug,
                    self._media_root / seg["path"],
                    seg["started_at"],
                    sample.captured_at,
                    sample.bbox,
                    sample.ring_edge,
                    sample.ref,
                    open_segment=seg["ended_at"] is None,
                )
                if got != _NOT_YET:
                    return got
            # A new minute's segment is indexed when the recorder's next pass
            # sees it, and the open one grows a fragment every second or so.
            await asyncio.sleep(_LIVE_RETRY_S)

    async def _handle(self, sample: LiveSample) -> None:
        st = self._tracks.get((sample.slug, sample.local_track_id))
        try:
            got = await self._read(sample)
        finally:
            if st is not None:
                st.waiting = False
        if isinstance(got, str):
            self._incr("native_live_stale" if got == _NOT_YET else "native_live_empty")
            return
        if got.px <= sample.ring_px:
            self._incr("native_live_empty")
            return
        await _file_face(self._pool, self._crops_dir, self._model_key, sample.sample_id, got)
        self._incr("native_live_faces")
        if got.px < FACE_ID_MIN_PX or st is None:
            return
        st.faces += 1
        if st.faces == 1:
            log.info(
                "%s track %s: live face from the recording — %.0f px against %.0f "
                "on the ring, %.1f s after the sample",
                sample.slug,
                sample.local_track_id,
                got.px,
                sample.ring_px,
                time.time() - sample.captured_at.timestamp(),
            )

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                sample = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except TimeoutError:
                continue
            try:
                await self._handle(sample)
            except Exception:
                log.exception("live native face read failed — continuing")


def _vec(v: np.ndarray) -> str:
    from baba_core.pgvector import vector_literal

    return vector_literal(v)
