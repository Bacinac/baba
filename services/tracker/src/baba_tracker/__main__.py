"""Per-camera tracker with inline OSNet ReID.

Pipeline (per detection batch from NATS `baba.detections.<camera_id>`):

  1. Decode detections + look up the matching SHM ring frame by sequence
     (the ingestor writes the NV12 frame buffer into a per-camera POSIX
     shared-memory ring; the tracker attaches the same ring through the
     shared `baba-shm` volume, so the `FrameRingReader` lookup is zero-copy).
  2. For each detection passing the class filter, slice the bbox out of
     the NV12 buffer, convert that crop only to RGB (cheap — typical
     person crop is ~100×300 px), and stack into an OSNet input batch.
  3. Run OSNet x0_25 → 512-dim L2-normalised appearance feature per
     detection.
  4. Hand the detections + features to a per-camera `norfair.Tracker`
     instance. Norfair's `reid_distance_function` (cosine over the
     OSNet features) recovers lost tracks across brief occlusions
     (person ducks behind a tree, car passes a pillar) without ID
     swap.
  5. Translate Norfair's `TrackedObject` list into our existing
     `TrackWire` shape so embedder + event-manager don't need to
     change anything downstream.
  6. Maintain the existing `MotionTracker` state machine independently
     of the tracker backend — that's about centroid stillness, not
     about which library does association.

If `BABA_TRACKER_REID_MODEL` is empty or the file is missing, the
tracker falls back to Norfair's pure-IoU association (no
`reid_distance_function`, no OSNet load). That keeps the service
runnable on a stripped-down deployment that hasn't downloaded the
ReID weights yet.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import signal
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import msgspec
import numpy as np
from baba_core import StatsCollector, drain_quietly, mask_credentials, setup_logging
from baba_core.embed import OSNetOnnxBackend
from baba_core.frame_ring import FrameRingReader, RingFrame
from baba_core.native import run_native
from baba_core.nats_conn import connect as nats_connect
from baba_core.phantom_match import DEFAULT_MIN_BIRTHS as PHANTOM_DEFAULT_MIN_BIRTHS
from baba_core.phantom_match import DEFAULT_MIN_SPAN_S as PHANTOM_DEFAULT_MIN_SPAN_S
from baba_core.phantom_match import REAL_SUBJECT_CONF as PHANTOM_DEFAULT_REAL_CONF
from baba_core.pipeline_settings import Settings
from baba_core.runtime import run_service
from baba_core.tunables import TRACKING_TUNABLES
from baba_core.wire import (
    SUBJECT_ACTIVITY_TEMPLATE,
    SUBJECT_TELEMETRY_TEMPLATE,
    SUBJECT_TRACKS_TEMPLATE,
    ActivityMessage,
    DetectionsMessage,
    DetectionWire,
    TrackerTelemetry,
    TracksMessage,
    TrackWire,
)
from home_core.health import HealthMarker
from home_core.tasks import spawn
from norfair.tracker import TrackedObject, Tracker

from baba_tracker.anchor_hold import AnchorHold
from baba_tracker.association import PerCameraTrackers, _advance, _last_track_embedding
from baba_tracker.camera_settings import CameraSettings
from baba_tracker.camera_view import CameraViews, ViewStore, luma
from baba_tracker.config import TrackerConfig
from baba_tracker.crops import _crop
from baba_tracker.identity_stamp import IdentityStamp
from baba_tracker.lens_objects import LensObjects
from baba_tracker.motion import (
    MOTION_ACTIVE,
    MOTION_PARKED,
    MOTION_STATIONARY,
    MotionTracker,
)
from baba_tracker.norfair_wire import _build_norfair_detections, _DetData, _tracked_to_wire
from baba_tracker.phantom_spots import PhantomSpots
from baba_tracker.track_smoothing import BoxHold, ClassStabilizer
from baba_tracker.zone_masks import ZoneMasks

log = logging.getLogger("baba.tracker")

# Wire formats (frame-in detections, tracks-out) live in baba_core.wire —
# one canonical schema shared by every producer/consumer. `_DetData` in
# norfair_wire is tracker-internal (norfair opaque payload), not on the bus.

SUBJECT_DETECTIONS_IN = "baba.detections.*"


_PERSON_CLASS_ID = 0


# ---------------------------------------------------------------------------
# Service core.
# ---------------------------------------------------------------------------

_INTAKE_QUEUE_MAX = 64
_DROP_LOG_EVERY_S = 5.0


def _load_reid(cfg: TrackerConfig) -> OSNetOnnxBackend | None:
    """OSNet, or None for IoU-only tracking.

    A missing model file falls back to IoU-only so a stripped-down deployment
    still starts, with a clear warning; the operator can drop the ONNX in and
    bounce the container. A production build (`require_reid`) refuses that
    instead: silently downgrading to IoU-only means ID swaps through
    occlusions while reporting healthy.
    """
    reid: OSNetOnnxBackend | None = None
    if cfg.reid_model_path:
        model_path = Path(cfg.reid_model_path)
        if model_path.exists():
            try:
                reid = OSNetOnnxBackend(model_path)
            except Exception:
                log.exception(
                    "osnet load failed (path=%s) — falling back to IoU-only tracker",
                    model_path,
                )
        else:
            log.warning(
                "BABA_TRACKER_REID_MODEL=%s missing on disk — falling back to IoU-only tracker",
                model_path,
            )
    if reid is None and cfg.require_reid:
        raise RuntimeError(
            f"OSNet ReID unavailable (model={cfg.reid_model_path!r}) but require_reid is set "
            "(BABA_VARIANT nvidia/intel). Provide the ONNX in /models or set "
            "BABA_REQUIRE_REID=0 to explicitly run IoU-only tracking."
        )
    return reid


def _tunables(cfg: TrackerConfig) -> Settings:
    """Operator-tunable thresholds: env supplies the deployment default, the
    `tracking_defaults` row overrides it, and everything READS from here
    rather than copying — so a change in the UI lands on the next tick
    instead of the next restart."""
    return Settings(
        TRACKING_TUNABLES,
        {
            "anchor_hold_dist": cfg.anchor_hold_dist,
            "anchor_miss_limit": cfg.anchor_miss_limit,
            "anchor_check_interval_s": cfg.anchor_check_interval_s,
            "anchor_max_age_h": cfg.anchor_max_age_h,
            "anchor_max_age_nonperson_h": cfg.anchor_max_age_nonperson_h,
            "anchor_corroboration_min": cfg.anchor_corroboration_min,
            "identity_pet_threshold": cfg.identity_pet_threshold,
            "identity_margin": cfg.identity_margin,
            "reid_distance_threshold": cfg.reid_distance_threshold,
            "static_move_min_px": cfg.static_move_min_px,
            "static_window_ms": cfg.static_window_ms,
            "emit_stale_s": cfg.emit_stale_s,
            "phantom_min_births": PHANTOM_DEFAULT_MIN_BIRTHS,
            "phantom_min_span_s": PHANTOM_DEFAULT_MIN_SPAN_S,
            "phantom_real_subject_conf": PHANTOM_DEFAULT_REAL_CONF,
        },
    )


async def _every(stop: asyncio.Event, seconds: float) -> AsyncIterator[None]:
    """Tick every `seconds` until `stop` is set; a stop mid-wait ends it at once."""
    while True:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        if stop.is_set():
            return
        yield


@dataclass
class _TrackState:
    """Everything one camera keeps per Norfair track id.

    Norfair's id counter lives on its Tracker instance, so a rebuilt one
    numbers from 1 again. Dropping this whole keeps the new id 1 from
    inheriting the old id 1's motion history and parked timer, its class
    votes, its held box and its birth qualification.
    """

    motion: MotionTracker
    classes: ClassStabilizer = field(default_factory=ClassStabilizer)
    box_hold: BoxHold = field(default_factory=BoxHold)
    # Two-threshold tracking: ids that have matched a birth-eligible
    # detection. Only these are emitted; `_tracked_to_wire` latches on
    # qualify and prunes on death.
    birth_qualified: set[int] = field(default_factory=set)
    # tid → (id(last_detection), last_matched_ns) for the emission staleness
    # cutoff — see _tracked_to_wire.
    match_freshness: dict[int, tuple[int, int]] = field(default_factory=dict)


@dataclass
class _Telemetry:
    """A camera's window for baba.telemetry.tracker.<slug>, flushed each minute."""

    births: int = 0
    flips: int = 0
    known: dict[int, int] = field(default_factory=dict)
    states: tuple[int, int, int] = (0, 0, 0)


@dataclass
class _Camera:
    """What the tracker knows about the camera itself. Survives a Norfair
    rebuild: the ring reader, the frame counter and the telemetry are still
    true when the track ids restart."""

    seen_ns: int = 0
    frames: int = 0
    # Previous batch's ingest timestamp — `_advance` replays the gap so
    # Norfair's decay stays time-correct when the ingestor drops to idle_fps.
    last_batch_ns: int | None = None
    reader: FrameRingReader | None = None
    telemetry: _Telemetry = field(default_factory=_Telemetry)
    no_crop_warned_ns: int = 0
    view_load_tried_ns: int = 0
    class_drop_warned_ns: dict[str, int] = field(default_factory=dict)


class _Intake:
    """One bounded queue and drain worker per camera.

    A slow or bursting camera backs up, and at the bound drops, only its own
    frames instead of stalling the single subscription callback for every
    camera. ~4 s of headroom at the cameras' detection rate. Overflow drops the
    STALEST frame (the tracker wants the freshest position) and says so,
    rate-limited per camera — nats.py's own subscription-level drop is silent
    and names no camera.
    """

    def __init__(
        self,
        handle: Callable[[DetectionsMessage], Awaitable[None]],
        stats: StatsCollector,
    ) -> None:
        self._handle = handle
        self._stats = stats
        self._queues: dict[str, asyncio.Queue[DetectionsMessage]] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._drop_logged: dict[str, float] = {}

    def put(self, wire: DetectionsMessage) -> None:
        cam = wire.camera_id
        q = self._queues.get(cam)
        if q is None:
            q = self._queues[cam] = asyncio.Queue(maxsize=_INTAKE_QUEUE_MAX)
            self._workers[cam] = spawn(self._drain(q), name=f"tracker-intake-{cam}", log=log)
        if not q.full():
            q.put_nowait(wire)
            return
        q.get_nowait()
        q.put_nowait(wire)
        self._stats.incr("dropped")
        now = time.monotonic()
        if now - self._drop_logged.get(cam, 0.0) >= _DROP_LOG_EVERY_S:
            self._drop_logged[cam] = now
            log.warning(
                "tracker slow consumer cam=%s: intake queue full (%d), "
                "dropping stale frames — detections arriving faster than tracked",
                cam,
                _INTAKE_QUEUE_MAX,
            )

    async def _drain(self, q: asyncio.Queue[DetectionsMessage]) -> None:
        while True:
            await self._handle(await q.get())

    def drop(self, cam: str) -> None:
        self._queues.pop(cam, None)
        self._drop_logged.pop(cam, None)
        w = self._workers.pop(cam, None)
        if w is not None:
            w.cancel()

    async def stop(self) -> None:
        workers = list(self._workers.values())
        for w in workers:
            w.cancel()
        for w in workers:
            with contextlib.suppress(asyncio.CancelledError):
                await w


class TrackerService:
    """Association and publication for every camera on the bus."""

    def __init__(self, cfg: TrackerConfig, nc, reid: OSNetOnnxBackend | None) -> None:
        self._cfg = cfg
        self._nc = nc
        self._reid = reid
        self._tunables = _tunables(cfg)
        self.stats = StatsCollector(service="tracker")
        self._health = HealthMarker("baba", "tracker")
        self._encoder = msgspec.msgpack.Encoder()
        self._decoder = msgspec.msgpack.Decoder(DetectionsMessage)
        self._lens = LensObjects()
        self._views = CameraViews()
        self._view_store: ViewStore | None = None
        self._trackers = PerCameraTrackers(cfg, reid, self._tunables, self._reset_tracks)
        # The hold and the identity stamp are appearance comparisons in OSNet
        # space, so without ReID both stay off rather than degrade to
        # something that can't tell a person from a couch.
        self._anchor_hold = AnchorHold(
            self._tunables, classes=cfg.anchor_classes, available=reid is not None
        )
        self._ident_stamp = IdentityStamp(cfg.dsn, self._tunables, available=reid is not None)
        self._settings = CameraSettings(
            cfg.dsn, on_change=self._apply_camera_settings, tunables=self._tunables
        )
        self._spots: PhantomSpots | None = None
        self._zones: ZoneMasks | None = None
        self._cameras: dict[str, _Camera] = {}
        self._tracks: dict[str, _TrackState] = {}
        self._intake = _Intake(self.handle, self.stats)
        # OSNet off the event loop: one thread, so every camera's crops queue
        # for the same session instead of contending for it, while the loop
        # keeps associating and publishing for the others.
        self._osnet = (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="osnet")
            if reid is not None
            else None
        )

    async def start(self) -> None:
        await self._settings.start()
        await self._settings.publish_defaults(self._tunables)
        # Static-phantom suppression (self-learning) + ignore zones (operator).
        # Both fail toward MORE detections: if Postgres is unreachable neither
        # can load, nothing is suppressed, and the tracker behaves exactly as
        # it did before they existed. That is the safe direction — a phantom
        # the operator can see beats a person silently dropped — so this must
        # not be fatal the way a missing OSNet model is.
        spots = PhantomSpots(self._cfg.dsn, self._tunables)
        try:
            await spots.start()
        except Exception:
            log.exception("phantom spots failed to start — static-clutter suppression is OFF")
        else:
            self._spots = spots
        zones = ZoneMasks(self._cfg.dsn)
        try:
            await zones.start()
        except Exception:
            log.exception("ignore zones failed to load — no camera is masked")
        else:
            self._zones = zones
        # Without its reference bank the view check has nothing to compare
        # with, and learning afresh would call wherever the camera looks now
        # home. It says nothing instead; tracking is untouched.
        views = ViewStore(self._cfg.dsn)
        try:
            await views.start()
        except Exception:
            log.exception("view references failed to load — a moved camera is NOT reported")
        else:
            self._view_store = views

    def background(self, stop: asyncio.Event) -> list[asyncio.Task[None]]:
        return [
            spawn(self._beat(stop), name="tracker-health", log=log),
            spawn(self._evict_idle(stop), name="tracker-idle-cleanup", log=log),
            spawn(self._flush_telemetry(stop), name="tracker-telemetry", log=log),
            spawn(self._flush_spots(stop), name="tracker-spots-flush", log=log),
            spawn(self._flush_views(stop), name="tracker-views-flush", log=log),
            spawn(self._ident_stamp.refresh_loop(), name="tracker-identity-refresh", log=log),
        ]

    async def stop(self) -> None:
        await self._intake.stop()
        if self._osnet is not None:
            self._osnet.shutdown(wait=True, cancel_futures=True)
        await self.stats.stop()
        await self._settings.stop()
        if self._spots is not None:
            # Flushes the in-flight window before closing the pool.
            await self._spots.stop()
        if self._zones is not None:
            await self._zones.stop()
        if self._view_store is not None:
            await self._view_store.stop()
        for cam in self._cameras.values():
            if cam.reader is not None:
                with contextlib.suppress(Exception):
                    cam.reader.detach()

    async def route(self, msg) -> None:
        # The subscription callback only decodes and hands off to the owning
        # camera's queue; it never waits on tracking work.
        try:
            wire = self._decoder.decode(msg.data)
        except Exception:
            log.exception("tracker: undecodable detection message dropped")
            return
        self._intake.put(wire)

    async def handle(self, wire: DetectionsMessage) -> None:
        try:
            await self._track(wire)
        except Exception:
            log.exception("tracker handler failed")

    # --- per-camera state ---------------------------------------------------

    def _camera(self, slug: str) -> _Camera:
        cam = self._cameras.get(slug)
        if cam is None:
            cam = self._cameras[slug] = _Camera()
        return cam

    def _track_state(self, slug: str) -> _TrackState:
        ts = self._tracks.get(slug)
        if ts is None:
            ts = self._tracks[slug] = _TrackState(
                MotionTracker(
                    static_move_ratio=self._settings.stillness_ratio(
                        slug, self._cfg.static_move_ratio
                    ),
                    static_move_min_px=self._tunables.f("static_move_min_px"),
                    static_window_ms=self._tunables.i("static_window_ms"),
                    park_threshold_ms=self._settings.park_ms(slug, self._cfg.park_threshold_ms),
                )
            )
        return ts

    def _reset_tracks(self, slug: str) -> None:
        """Forget everything keyed by this camera's track ids, keeping the
        camera itself."""
        self._tracks.pop(slug, None)
        if self._spots is not None:
            # Per-track bookkeeping only — the birth evidence for this camera
            # stays in Postgres and reloads if the camera comes back.
            self._spots.evict_camera(slug)
        self._anchor_hold.forget_camera(slug)
        self._lens.forget_tracks(slug)

    def _evict(self, slug: str) -> None:
        """Drop every piece of per-camera state — the idle sweeper's and the
        settings listener's (camera disabled or removed in the UI)."""
        self._trackers.drop(slug)
        self._reset_tracks(slug)
        self._ident_stamp.forget_camera(slug)
        self._lens.forget_camera(slug)
        self._views.forget_camera(slug)
        self._intake.drop(slug)
        cam = self._cameras.pop(slug, None)
        if cam is not None and cam.reader is not None:
            with contextlib.suppress(Exception):
                cam.reader.detach()

    def _apply_camera_settings(self) -> None:
        """Push fresh per-camera stillness params onto LIVE MotionTrackers
        (state survives) and evict cameras the operator disabled."""
        for slug, ts in list(self._tracks.items()):
            ts.motion.set_params(
                self._settings.stillness_ratio(slug, self._cfg.static_move_ratio),
                self._settings.park_ms(slug, self._cfg.park_threshold_ms),
                int(self._tunables.f("static_window_ms")),
                float(self._tunables.f("static_move_min_px")),
            )
        for slug in self._settings.disabled_slugs():
            if slug in self._cameras or slug in self._tracks:
                log.info("evicting disabled camera state cam=%s", slug)
                self._evict(slug)

    # --- one detection batch ------------------------------------------------

    async def _track(self, wire: DetectionsMessage) -> None:
        slug = wire.camera_id
        self.stats.incr("messages")
        self.stats.incr("detections_in", len(wire.detections))
        cam = self._camera(slug)
        cam.seen_ns = time.time_ns()
        tracker = self._trackers.get(
            slug,
            self._settings.lost_seconds(slug, self._cfg.lost_track_seconds),
            self._settings.reid_lost_seconds(slug, self._cfg.reid_lost_seconds),
        )
        ts = self._track_state(slug)

        dets = self._admit(wire)
        frame, crops = self._frame(wire, cam, dets)
        norfair_dets, n_no_crop, dropped_class = await _build_norfair_detections(
            dets, crops, self._embed if self._reid is not None else None, self._cfg.class_id_filter
        )
        self._warn_unusable(wire, cam, len(dets), n_no_crop, dropped_class)
        with self.stats.timer("assoc_ms"):
            tracked = _advance(
                tracker,
                norfair_dets,
                self._dt(cam, wire),
                self._cfg.frame_rate,
                self._tunables.f("reid_distance_threshold") if self._reid is not None else None,
            )
        # Stamp each Norfair object with the tick it FIRST appeared on —
        # including while it is still initialising, which is the whole point:
        # by the time an object earns an id and clears the birth gate, the
        # subject has been on camera for seconds. Stored ON the object (no id()
        # bookkeeping: Python reuses ids after GC, and this dies with the
        # object instead of leaking or colliding).
        for to in tracker.tracked_objects:
            if getattr(to, "_baba_first_ns", None) is None:
                to._baba_first_ns = wire.timestamp_ns  # pyright: ignore[reportAttributeAccessIssue] — our own stamp on norfair's object
        tracks_out, flips, arrived = _tracked_to_wire(
            tracked,
            ts.motion,
            ts.classes,
            ts.box_hold,
            wire.timestamp_ns,
            ts.birth_qualified,
            slug=slug,
            spots=self._spots,
            zones=self._zones,
            frame_width=wire.frame_width,
            frame_height=wire.frame_height,
            last_matched=ts.match_freshness,
            emit_stale_ns=int(self._tunables.f("emit_stale_s") * 1e9),
        )
        tracks_out = self._lens.screen(
            slug, tracks_out, frame, wire.timestamp_ns, wire.frame_width, wire.frame_height, _crop
        )
        view_moved_ns = await self._view(wire, cam, frame)
        appearance = self._appearances(tracked)
        if self._anchor_hold.enabled:
            tracks_out = await self._hold(wire, ts, tracks_out, arrived, appearance, frame, dets)
        # Identity at the source: name matched pets/vehicles on the wire. Runs
        # AFTER the anchor merge so a held car keeps its name (sticky per track
        # id — the synthetic wire reuses the id).
        if self._ident_stamp.enabled:
            tracks_out = self._ident_stamp.stamp(slug, tracks_out, appearance, wire.timestamp_ns)
        self._count(cam, wire, tracks_out, flips)
        self.stats.incr("tracks_out", len(tracks_out))
        self.stats.observe("active_tracks", len(tracked))
        self.stats.set_gauge("cameras", len(self._trackers))

        await self._nc.publish(
            SUBJECT_ACTIVITY_TEMPLATE.format(camera_id=slug),
            self._encoder.encode(self._activity(wire, tracker, ts, tracks_out)),
        )
        ts.motion.gc(wire.timestamp_ns)
        ts.classes.gc(wire.timestamp_ns)
        ts.box_hold.gc(wire.timestamp_ns)
        cam.frames += 1
        await self._nc.publish(
            SUBJECT_TRACKS_TEMPLATE.format(camera_id=slug),
            self._encoder.encode(
                TracksMessage(
                    camera_id=slug,
                    sequence=wire.sequence,
                    timestamp_ns=wire.timestamp_ns,
                    tracks=tracks_out,
                    pts_ns=wire.pts_ns,
                    frame_width=wire.frame_width,
                    frame_height=wire.frame_height,
                    epoch=self._trackers.epoch(slug),
                    lens_obstructions=self._lens.obstructions(slug),
                    view_moved_ns=view_moved_ns,
                )
            ),
        )
        if cam.frames % 30 == 0:
            log.info(
                "camera=%s frames_tracked=%d active_tracks=%d reid=%s",
                slug,
                cam.frames,
                len(tracks_out),
                "on" if self._reid is not None else "off",
            )

    def _ignored(self, wire: DetectionsMessage, bbox: tuple[float, float, float, float]) -> bool:
        if self._zones is None or wire.frame_width <= 0 or wire.frame_height <= 0:
            return False
        fw, fh = wire.frame_width, wire.frame_height
        return self._zones.ignored(
            wire.camera_id, (bbox[0] / fw, bbox[1] / fh, bbox[2] / fw, bbox[3] / fh)
        )

    def _admit(self, wire: DetectionsMessage) -> list[DetectionWire]:
        """This batch's detections minus operator-declared dead ground.

        Ignored ground dies at the INPUT, not just at emission. The
        emission-only gate kept feeding Norfair: the fan's detections birthed
        an internal (never-emitted) track every few seconds, the activity
        verdict counted it as "initializing" round the clock, and the camera
        never earned its idle rate — the plant ran at full speed to discard
        the same junk. Dropping them here also spares their OSNet crops and
        keeps them out of anchor corroboration and re-seat candidate pools.
        """
        kept = [d for d in wire.detections if not self._ignored(wire, (d.x1, d.y1, d.x2, d.y2))]
        if len(kept) != len(wire.detections):
            self.stats.incr("dets_ignored_zone", len(wire.detections) - len(kept))
        return kept

    def _frame(
        self, wire: DetectionsMessage, cam: _Camera, dets: list[DetectionWire]
    ) -> tuple[RingFrame | None, list[np.ndarray | None]]:
        """The ring frame this batch was detected on, and each detection's RGB crop.

        A sequence that has aged out of the ring gives no frame: the tick is
        still tracked, by IoU alone, since a missing frame is usually
        transient (camera reset, ring re-init) and shouldn't drop tracks.
        Fetched even on a 0-detection batch while the camera holds an
        appearance anchor — the anchor check needs the pixels precisely when
        the detector sees nothing.
        """
        crops: list[np.ndarray | None] = [None] * len(dets)
        if self._reid is None or not (dets or self._anchor_hold.has(wire.camera_id)):
            return None, crops
        frame = self._ring_frame(wire, cam)
        if frame is not None:
            for i, d in enumerate(dets):
                crops[i] = _crop(frame, (d.x1, d.y1, d.x2, d.y2))
        return frame, crops

    def _ring_frame(self, wire: DetectionsMessage, cam: _Camera) -> RingFrame | None:
        try:
            if cam.reader is None:
                cam.reader = FrameRingReader(wire.camera_id)
            return cam.reader.get_by_sequence(wire.sequence)
        except Exception:
            log.exception("frame ring lookup failed cam=%s", wire.camera_id)
            return None

    async def _view(
        self, wire: DetectionsMessage, cam: _Camera, frame: RingFrame | None
    ) -> int | None:
        """Whether this camera still looks where it has looked before
        (camera_view.py): one small luma picture every ten seconds, on the CPU."""
        slug = wire.camera_id
        store = self._view_store
        if store is None:
            return None
        try:
            if not self._views.loaded(slug):
                if wire.timestamp_ns - cam.view_load_tried_ns < int(60e9):
                    return None
                cam.view_load_tried_ns = wire.timestamp_ns
                self._views.load(slug, await store.load(slug))
            if self._settings.turned_away(slug):
                self._views.stand_down(slug)
                return None
            home_ns = self._settings.home_set_ns(slug)
            if home_ns is not None:
                await store.drop(slug, self._views.new_home(slug, home_ns))
            if self._views.due(slug, wire.timestamp_ns):
                if frame is None:
                    frame = self._ring_frame(wire, cam)
                if frame is not None:
                    await store.apply(
                        slug, self._views.observe(slug, luma(frame), wire.timestamp_ns)
                    )
        except Exception:
            log.exception("view check failed cam=%s", slug)
        return self._views.verdict(slug)

    def _warn_unusable(
        self,
        wire: DetectionsMessage,
        cam: _Camera,
        n_dets: int,
        n_no_crop: int,
        dropped_class: dict[str, int],
    ) -> None:
        now = time.time_ns()
        for cname, n in dropped_class.items():
            self.stats.incr("dets_dropped_class", n)
            if now - cam.class_drop_warned_ns.get(cname, 0) > int(600e9):
                cam.class_drop_warned_ns[cname] = now
                log.warning(
                    "cam=%s dropping %r detections — the detector publishes "
                    "it but BABA_TRACKER_CLASSES does not list it, so it can "
                    "never become a track. Enabling a class in Settings is "
                    "not enough on its own; this list has to agree.",
                    wire.camera_id,
                    cname,
                )
        if n_no_crop:
            # Tracking continues without appearance (IoU only), but re-ID is
            # blind for these — say so. A frame-ring stall used to discard
            # them outright and blind the pipeline in silence.
            self.stats.incr("dets_without_crop", n_no_crop)
            if now - cam.no_crop_warned_ns > int(30e9):
                cam.no_crop_warned_ns = now
                log.warning(
                    "cam=%s %d/%d detections have no crop — frame %d missing "
                    "from the ring; tracking them by IoU only, re-ID degraded "
                    "(camera fps too high for the pipeline, or the ring was "
                    "recreated and this reader is behind)",
                    wire.camera_id,
                    n_no_crop,
                    n_dets,
                    wire.sequence,
                )

    def _dt(self, cam: _Camera, wire: DetectionsMessage) -> float:
        prev, cam.last_batch_ns = cam.last_batch_ns, wire.timestamp_ns
        if prev is not None and wire.timestamp_ns > prev:
            return (wire.timestamp_ns - prev) / 1e9
        return 1.0 / self._cfg.frame_rate

    def _appearances(self, tracked: list[TrackedObject]) -> dict[int, np.ndarray]:
        """This tick's OSNet appearance per live track — shared by the anchor
        (settled-subject snapshot) and the identity stamp."""
        if not (self._anchor_hold.enabled or self._ident_stamp.enabled):
            return {}
        out: dict[int, np.ndarray] = {}
        for to in tracked:
            if to.id is None:
                continue
            e = _last_track_embedding(to)
            if e is not None:
                out[int(to.id)] = e
        return out

    async def _embed(self, crops: list[np.ndarray]) -> np.ndarray:
        reid = self._reid
        assert reid is not None

        def run() -> np.ndarray:
            with self.stats.timer("reid_ms"):
                return reid.embed(crops)

        return await run_native(run, executor=self._osnet)

    async def _embed_at(
        self, frame: RingFrame, bbox: tuple[float, float, float, float]
    ) -> np.ndarray | None:
        c = _crop(frame, bbox)
        if c is None or c.size == 0 or self._reid is None:
            return None
        e = await self._embed([c])
        return e[0] if len(e) else None

    async def _hold(
        self,
        wire: DetectionsMessage,
        ts: _TrackState,
        tracks_out: list[TrackWire],
        arrived: dict[int, bool],
        appearance: dict[int, np.ndarray],
        frame: RingFrame | None,
        dets: list[DetectionWire],
    ) -> list[TrackWire]:
        """This tick's emissions merged with the appearance anchors' holds.

        Settled subjects register or refresh their anchor from the emitted
        tracks; an anchor whose track died emits a synthetic hold wire while
        the spot still LOOKS like them. Downstream (telemetry, activity
        verdict, event-manager) sees one merged list — the hold reads as a
        parked track, which is the point; only `held` says it is no detection,
        so it never votes on what the subject is.
        """
        slug = wire.camera_id
        crop_embed = functools.partial(self._embed_at, frame) if frame is not None else None
        for w in tracks_out:
            await self._anchor_hold.note(
                slug,
                w,
                appearance.get(w.track_id),
                wire.timestamp_ns,
                wire.frame_width,
                wire.frame_height,
                crop_embed,
                arrived=arrived.get(w.track_id, False),
            )
        held, continuations = await self._anchor_hold.sweep(
            slug,
            tracks_out,
            crop_embed,
            wire.timestamp_ns,
            # Every published detection, not only the anchorable classes: the
            # hold decides for itself which of them may corroborate which
            # subject. Filtering here threw away the patio's dog/cat boxes,
            # which are overwhelmingly the SAME SEATED PERSON under a flipped
            # label — measured 8k-19k pet detections and up to 3956 class
            # flips a day on that one camera.
            candidate_dets=[(d.class_id, (d.x1, d.y1, d.x2, d.y2)) for d in dets],
            frame_w=wire.frame_width,
            frame_h=wire.frame_height,
            emb_by_tid=appearance,
            is_ignored=functools.partial(self._ignored, wire),
        )
        # Stitch the seam. The hold just proved this new id is the subject it
        # was holding, so say so on the wire rather than leaving the
        # event-manager to rediscover it through re-ID — which is exactly what
        # fails on a person sitting with their back to the camera.
        if continuations:
            # The successor inherits "arrived under its own power" — see
            # MotionTracker.inherit_arrival. Before the next tick's note() so
            # the new track is anchor-eligible from its first emission, not
            # after re-earning travel.
            for tid in continuations:
                ts.motion.inherit_arrival(tid)
            tracks_out = [
                msgspec.structs.replace(
                    t,
                    continues_track_id=continuations[t.track_id][0],
                    identity_gid=t.identity_gid or continuations[t.track_id][1],
                    identity_name=t.identity_name or continuations[t.track_id][2],
                )
                if t.track_id in continuations
                else t
                for t in tracks_out
            ]
        return tracks_out + held

    def _count(
        self, cam: _Camera, wire: DetectionsMessage, tracks_out: list[TrackWire], flips: int
    ) -> None:
        tel = cam.telemetry
        tel.flips += flips
        for t in tracks_out:
            if t.track_id not in tel.known:
                tel.births += 1
            tel.known[t.track_id] = wire.timestamp_ns
        tel.states = (
            sum(1 for t in tracks_out if t.motion_state == MOTION_ACTIVE),
            sum(1 for t in tracks_out if t.motion_state == MOTION_STATIONARY),
            sum(1 for t in tracks_out if t.motion_state == MOTION_PARKED),
        )

    def _activity(
        self,
        wire: DetectionsMessage,
        tracker: Tracker,
        ts: _TrackState,
        tracks_out: list[TrackWire],
    ) -> ActivityMessage:
        """Scene-activity verdict for the ingestor's adaptive frame rate.

        "Active" = anything not parked, or a new object on its FIRST detection.
        Waiting for a track loses the fast pass: at idle fps a car crossing
        the frame is seen once or twice, and birth needs a second observation,
        so the camera ramped only if it had already caught the subject twice.

        What keeps a parked-only scene idle is where the detection lands, not
        a wait: a box on a parked static-ghost chain or on a learned phantom
        spot is clutter re-flickering. (The earlier two-tick inertia counted
        only objects NOT seen again — a newcomer seen twice is no longer
        initializing — so it ramped on exactly the one-frame flickers.)
        Anything but a person must also clear the birth threshold: a box that
        can never start a track buys nothing at full rate. A person ramps on
        any score, because a second of verdict latency on a person is a second
        of missed coverage.
        """
        incoming = 0
        for to in tracker.tracked_objects:
            if not getattr(to, "is_initializing", False) or not to.hit_counter_is_positive:
                continue
            det = to.last_detection
            data = det.data
            if not isinstance(data, _DetData):
                continue
            if data.class_id != _PERSON_CLASS_ID and not data.birth_eligible:
                continue
            pts = det.points
            det_bbox = (float(pts[0][0]), float(pts[0][1]), float(pts[1][0]), float(pts[1][1]))
            if ts.motion.matches_static_ghost(det_bbox, data.class_name, wire.timestamp_ns):
                continue
            if self._spots is not None and wire.frame_width > 0 and wire.frame_height > 0:
                fw, fh = wire.frame_width, wire.frame_height
                nbox = (det_bbox[0] / fw, det_bbox[1] / fh, det_bbox[2] / fw, det_bbox[3] / fh)
                if self._spots.suppresses_at(
                    wire.camera_id, data.class_name, nbox, data.confidence
                ):
                    continue
            incoming += 1
        n_parked = sum(1 for t in tracks_out if t.motion_state == MOTION_PARKED)
        return ActivityMessage(
            camera_id=wire.camera_id,
            active=incoming > 0 or n_parked < len(tracks_out),
            timestamp_ns=wire.timestamp_ns,
            n_tracks=len(tracks_out),
            n_incoming=incoming,
            n_parked=n_parked,
        )

    # --- background loops ---------------------------------------------------

    async def _beat(self, stop: asyncio.Event) -> None:
        self._health.touch()
        async for _ in _every(stop, 5):
            self._health.touch()

    async def _evict_idle(self, stop: asyncio.Event) -> None:
        idle_ns = self._cfg.camera_idle_s * 1_000_000_000
        async for _ in _every(stop, 30):
            now = time.time_ns()
            for slug in [s for s, cam in self._cameras.items() if now - cam.seen_ns > idle_ns]:
                self._evict(slug)
                log.info(
                    "evicted idle camera state cam=%s (no detections > %ds)",
                    slug,
                    self._cfg.camera_idle_s,
                )

    async def _flush_telemetry(self, stop: asyncio.Event) -> None:
        last = time.monotonic()
        async for _ in _every(stop, 60):
            now_mono = time.monotonic()
            prune_ns = time.time_ns() - 600_000_000_000  # forget ids idle >10 min
            for slug, cam in list(self._cameras.items()):
                tel = cam.telemetry
                tel.known = {k: v for k, v in tel.known.items() if v > prune_ns}
                a, st_, pk = tel.states
                anchor_stats = self._anchor_hold.drain_stats(slug)
                msg_out = TrackerTelemetry(
                    camera_id=slug,
                    window_s=now_mono - last,
                    births=tel.births,
                    flips=tel.flips,
                    n_active=a,
                    n_stationary=st_,
                    n_parked=pk,
                    anchors_held=anchor_stats.get("held", 0),
                    anchors_released=anchor_stats.get("released", 0),
                    anchors_released_uncorroborated=anchor_stats.get("uncorroborated", 0),
                    anchors_refused=anchor_stats.get("refused", 0),
                )
                tel.births = 0
                tel.flips = 0
                await self._nc.publish(
                    SUBJECT_TELEMETRY_TEMPLATE.format(source="tracker", camera_id=slug),
                    self._encoder.encode(msg_out),
                )
            last = now_mono

    async def _flush_spots(self, stop: asyncio.Event) -> None:
        # Birth evidence is counted in memory on the hot path and written back
        # on this timer — a phantom births ~1/min per camera, so per-birth
        # writes would be pure overhead. A crash loses at most one window; the
        # counts are cumulative and simply resume.
        ticks = 0
        async for _ in _every(stop, 30):
            if self._spots is None:
                continue
            await self._spots.flush()
            ticks += 1
            # ~every 30 min: pick up cameras added since start and drop spots
            # nothing has been born at for the prune window.
            if ticks % 60 == 0:
                await self._spots.refresh()
                await self._spots.prune()
                total, sup = self._spots.stats()
                log.info("phantom spots: %d tracked, %d suppressing", total, sup)

    async def _flush_views(self, stop: asyncio.Event) -> None:
        # Which reference a view last matched decides which one a full bank
        # gives up; five minutes of that lost in a crash changes nothing.
        async for _ in _every(stop, 300):
            if self._view_store is None:
                continue
            for slug in self._views.slugs():
                try:
                    await self._view_store.touch(slug, self._views.matched(slug))
                except Exception:
                    log.exception("view references not saved cam=%s", slug)


async def run(cfg: TrackerConfig) -> None:
    nc = await nats_connect(cfg.nats_url, name="tracker")
    log.info("connected to %s", mask_credentials(cfg.nats_url))
    reid = _load_reid(cfg)
    service = TrackerService(cfg, nc, reid)
    await service.start()
    await nc.subscribe(SUBJECT_DETECTIONS_IN, cb=service.route)
    log.info(
        "subscribed to %s (class filter: %s, reid: %s)",
        SUBJECT_DETECTIONS_IN,
        cfg.class_id_filter or "ALL",
        "on" if reid is not None else "off",
    )
    await service.stats.start(nc)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    tasks = service.background(stop)
    await stop.wait()
    for t in tasks:
        t.cancel()
    for t in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await t
    await service.stop()
    await drain_quietly(nc)


def main() -> None:
    setup_logging("tracker")
    cfg = TrackerConfig.from_env()
    run_service(run(cfg))


if __name__ == "__main__":
    main()
