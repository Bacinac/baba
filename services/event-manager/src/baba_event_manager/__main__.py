"""Track lifecycle, zone events, identity assignment and durable finalization."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import signal
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

import asyncpg
import msgspec
from baba_core import (
    PET_GROUP,
    VEHICLE_GROUP,
    StatsCollector,
    canonical_class,
    drain_quietly,
    setup_logging,
)
from baba_core.events import TrackEvent
from baba_core.face import set_canonical_face
from baba_core.nats_conn import connect as nats_connect
from baba_core.parked import parked_assignments
from baba_core.pg_listen import ResilientListener
from baba_core.pipeline_settings import Settings, publish_defaults
from baba_core.retention import ANONYMOUS, ENROLLED, tier_sql
from baba_core.runtime import run_service
from baba_core.task_owner import TaskOwner
from baba_core.tunables import REID_KEY, REID_TUNABLES
from baba_core.wire import SUBJECT_TELEMETRY_WILDCARD, TrackWire
from baba_core.wire import TracksMessage as _TracksMessage
from home_core.health import HealthMarker
from home_core.tasks import spawn
from nats.aio.client import Client as NATS

from baba_event_manager._state import CameraInfo, CameraResolver, TrackState
from baba_event_manager.config import EventManagerConfig
from baba_event_manager.events import write_track_event
from baba_event_manager.finalization import FinalizationQueue
from baba_event_manager.identity_rules import (
    ELIGIBLE_FACE,
    ENROLLED_FACES,
    face_args,
    survives_rivals,
)
from baba_event_manager.live_identity import LiveIdentityMatcher
from baba_event_manager.motion import note_motion
from baba_event_manager.naming import Naming, name_track, reference_kind_for_class
from baba_event_manager.observation import (
    continued_record,
    note_observation,
    open_record,
    travel_px,
    travel_ratio,
    votes_on_class,
)
from baba_event_manager.presence import PresenceRegistry
from baba_event_manager.snapshot import SnapshotBaker
from baba_event_manager.state_snapshot import Liveness, StateSnapshotPublisher
from baba_event_manager.thumbs import ThumbnailCapture
from baba_event_manager.zone_events import (
    ZoneVisits,
    leave_all_zones,
    open_zone_exits,
    zone_gate_verdict,
)

if TYPE_CHECKING:
    # Runtime import is deferred to start() (line ~318) so shapely isn't
    # pulled at module import; this block only feeds the type annotation.
    from baba_event_manager.zones import ZonesResolver

log = logging.getLogger("baba.event-manager")

SUBJECT_TRACKS_IN = "baba.tracks.*"

# A sample's `captured_at` and a track's [started_at, ended_at] both come from
# frame time, but a sample can belong to a frame just past the observation
# that closed the track — pad the claim window so the trailing few are kept.
_CLAIM_WINDOW_SLACK = timedelta(seconds=2)

# Only (re)bake the box-thumbnail when an ACTIVE detection beats the best-so-far
# confidence by at least this margin — bounds the decode+encode to a handful of
# times over a track's life (confidence climbs then plateaus) instead of every
# frame that ties a new high.
_THUMB_CONF_MARGIN = 0.03


@dataclass(slots=True, frozen=True)
class _Closed:
    """A track that existed, as classification left it."""

    cam: CameraInfo
    start_ns: int
    end_ns: int
    movement_px: float
    class_votes: dict[str, int]
    # suppressed_reason when a gate hides it, else None
    hidden_by: str | None

    @property
    def lifetime_ms(self) -> int:
        return (self.end_ns - self.start_ns) // 1_000_000

    @property
    def started_at(self) -> datetime:
        return datetime.fromtimestamp(self.start_ns / 1e9, tz=UTC)

    @property
    def ended_at(self) -> datetime:
        return datetime.fromtimestamp(self.end_ns / 1e9, tz=UTC)


class EventManager:
    def __init__(self, config: EventManagerConfig) -> None:
        self._config = config
        # Operator-tunable thresholds. Env is the deployment default; the
        # `reid_defaults` row overrides it. On change the whole config is
        # REBUILT from the catalogue in one loop, so all ~45 read sites go
        # live at once and a new knob needs no wiring here — the alternative,
        # a setter per threshold, is how one gets forgotten.
        self._tunables = Settings(REID_TUNABLES, {n: getattr(config, n) for n in REID_TUNABLES})
        self._stats = StatsCollector(service="event-manager")
        # state[camera_slug][local_track_id] = TrackState
        self._state: dict[str, dict[int, TrackState]] = {}
        # Per camera: its newest frame's time and the monotonic instant that
        # frame's message arrived here. Frame time trails the wall clock by the
        # decode latency, so a track's age is told on the camera's own clock.
        self._frame_clock: dict[str, tuple[int, int]] = {}
        self._state_lock = asyncio.Lock()
        self._lens_state: dict[str, bool] = {}
        self._view_state: dict[str, bool] = {}
        self._finalizations = FinalizationQueue(self._stats)
        self._notification_tasks = TaskOwner("event-manager-config", log)
        self._pool: asyncpg.Pool | None = None
        self._resolver = CameraResolver()
        self._zones: ZonesResolver | None = None
        # Lazy-imported to avoid pulling shapely / heatmap modules at
        # import time before EventManagerConfig is built.
        from baba_event_manager.heatmap import HeatmapAccumulator

        self._heatmap = HeatmapAccumulator()
        self._listener: ResilientListener | None = None
        self._nc: NATS | None = None
        # Authoritative per-camera snapshot for off-box consumers (DIDA
        # mirrors it and runs no sweeps of its own). Built once NATS is up.
        self._snapshot: StateSnapshotPublisher | None = None
        # Names people while they are still on screen, instead of at
        # finalize ~27 s later. Face only — see live_identity.py.
        self._live_identity: LiveIdentityMatcher | None = None
        # region_id -> {"slug", "state"} for the scene-status listener (the
        # NOTIFY carries only the id) and the snapshot seed. Who stands in an
        # occupied place is the registry's answer (place_occupancy → the
        # `parked` snapshot map), not anything held in RAM here.
        self._scene_regions: dict[str, dict] = {}
        self._stop = asyncio.Event()
        self._thumbs = ThumbnailCapture(
            Path(config.media_path),
            config.go2rtc_url,
            config.thumbnail_max_width,
            config.go2rtc_auth,
        )
        # Bakes the detection box onto the exact SHM frame it ran on, live
        # during the track — the primary thumbnail source (recording/live
        # snapshot are fallbacks). See snapshot.py.
        self._snapshot_baker = SnapshotBaker(config.thumbnail_max_width)
        self._zone_visits = ZoneVisits()

    async def run(self) -> None:
        # DB pool + initial camera map + zones
        from baba_event_manager.zones import ZonesResolver

        self._pool = await asyncpg.create_pool(self._config.dsn, min_size=1, max_size=4)
        self._zones = ZonesResolver()

        # Listen for camera + zone changes so add/remove camera or zone edits
        # are picked up live. Resilient: the initial refresh runs via
        # on_connect, and it re-runs after any DB drop so a zone/camera added
        # while the listener was down is reconciled (the recurring "zone
        # added but event-manager still says no-zones" bug).
        self._listener = ResilientListener(
            self._config.dsn,
            # scene_* too: the snapshot carries `scenes`, and the status
            # NOTIFY is the only live signal that a region flipped (config
            # changes fire scene_regions_changed, transitions land in events).
            [
                "cameras_changed",
                "zones_changed",
                "scene_regions_changed",
                "scene_status_changed",
                # Pipeline thresholds moved out of env into this row; without
                # the channel they would be UI-only again.
                "app_settings_changed",
                # The face slider used to be read once, at boot. Saving it
                # changed the row and the UI and nothing else, so the pipeline
                # went on matching at the old number until someone happened to
                # restart this service.
                "face_recognition_changed",
            ],
            on_notify=self._on_notify,
            on_connect=self._reconcile,
            name="event-manager-listen",
        )
        await self._listener.start()
        async with self._pool.acquire() as _c:
            await publish_defaults(_c, self._tunables)
            await self._refresh_tunables()

        # NATS subscription
        self._nc = await nats_connect(self._config.nats_url, name="event-manager")
        self._snapshot = StateSnapshotPublisher(self._nc)
        # Given a PROVIDER, not values: the matcher reads whatever the config
        # currently holds, so an operator edit reaches it without a setter.
        self._live_identity = LiveIdentityMatcher(lambda: self._config)
        self._presence = PresenceRegistry(self._pool)
        # Seed scene state now the publisher exists — the listener's
        # on_connect reconcile ran before NATS was up.
        async with self._pool.acquire() as _c:
            await self._seed_liveness(_c)
            await self._refresh_scene_regions(_c)
            await self._refresh_light_conditions(_c)
        decoder = msgspec.msgpack.Decoder(_TracksMessage)

        async def handler(msg) -> None:
            try:
                wire = decoder.decode(msg.data)
                await self._observe(wire)
            except Exception:
                log.exception("track handler failed")

        await self._nc.subscribe(SUBJECT_TRACKS_IN, cb=handler)
        await self._stats.start(self._nc)
        log.info("subscribed to %s", SUBJECT_TRACKS_IN)

        # Telemetry flight recorder: persist every per-camera minute bucket
        # (detector/tracker/ingestor) and run the deterministic watchers
        # that open/close telemetry_incidents over the recorded window.
        from baba_event_manager.telemetry import TelemetrySink

        telemetry_sink = TelemetrySink(self._pool)
        await self._nc.subscribe(SUBJECT_TELEMETRY_WILDCARD, cb=telemetry_sink.handle)
        telemetry_retention = spawn(
            telemetry_sink.retention_loop(), name="event-manager-telemetry-retention"
        )
        telemetry_watch = spawn(telemetry_sink.watch_loop(), name="event-manager-telemetry-watch")
        log.info("subscribed to %s", SUBJECT_TELEMETRY_WILDCARD)

        # Sweeper finalizes stale tracks
        sweeper = spawn(self._sweep_loop(), name="event-manager-sweeper")
        parked = spawn(self._parked_loop(), name="event-manager-parked")
        presence = spawn(self._presence_loop(), name="event-manager-presence")
        # Cleanup task reaps old per-observation embedding samples so the
        # table doesn't grow without bound. The canonical embedding lives
        # on `tracks.embedding` and is unaffected.
        cleanup = spawn(self._cleanup_loop(), name="event-manager-cleanup")
        # Heatmap flush task — periodic UPSERT of in-memory cell counts
        # into heatmap_daily. Restart loses at most the unflushed window.
        heatmap_flush = spawn(
            self._heatmap_flush_loop(),
            name="event-manager-heatmap",
        )
        # Re-ID resweep — re-links anonymous faces that finalize missed
        # (late face_embedding / reference enrolled after the fact).
        resweep = spawn(
            self._reid_resweep_loop(),
            name="event-manager-reid-resweep",
        )
        # State heartbeat — re-publish every camera's current snapshot on a slow
        # cadence so a mirror that connected/restarted during a quiet stretch
        # self-corrects, instead of latching stale state until the next real
        # change (which on a quiet camera may be hours away).
        heartbeat = spawn(
            self._state_heartbeat_loop(),
            name="event-manager-state-heartbeat",
        )
        liveness = spawn(self._liveness_loop(), name="event-manager-liveness")

        # Independent health touch — fires while the asyncio loop is
        # responsive even if no tracks are coming in (legitimate quiet
        # period). Compose healthcheck checks the file mtime is <30s old.
        tick = spawn(
            HealthMarker("baba", "event-manager").run_loop(), name="event-manager-health", log=log
        )

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._stop.set)
        await self._stop.wait()

        for task in (
            sweeper,
            parked,
            presence,
            cleanup,
            heatmap_flush,
            resweep,
            heartbeat,
            liveness,
            telemetry_retention,
            telemetry_watch,
            tick,
        ):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        await self._listener.stop()
        await self._notification_tasks.stop()
        await self._stats.stop()
        await drain_quietly(self._nc)
        await self._finalize_all_pending()
        await self._thumbs.close()
        self._snapshot_baker.close()
        await self._pool.close()

    async def _reconcile(self) -> None:
        # Full refresh of the camera map + zones. Runs on every (re)connect
        # of the LISTEN, so anything changed while the listener was down is
        # caught. Idempotent + cheap at v1 scale.
        assert self._pool is not None and self._zones is not None
        async with self._pool.acquire() as c:
            await self._resolver.refresh(c)
            await self._zones.refresh(c)
            await self._refresh_scene_regions(c)
            await self._refresh_light_conditions(c)
        await self._refresh_tunables()
        await self._refresh_face_threshold()

    async def _refresh_light_conditions(self, c) -> None:
        """Seed + refresh each camera's illumination band on the snapshot.

        Read from `cameras` rather than pushed from the telemetry sink that
        writes it: the row is the single source, and its NOTIFY already carries
        every write here — including a band switch, which updates that column.
        A hand edit therefore propagates the same way an automatic switch does.
        """
        if self._snapshot is None:
            return
        for row in await c.fetch("SELECT id, name, light_condition FROM cameras WHERE enabled"):
            await self._snapshot.update_light(str(row["id"]), row["name"], row["light_condition"])

    async def _refresh_scene_regions(self, c) -> None:
        """Load region_id → {slug, state} for the status NOTIFY (which carries
        only the id) and to seed the snapshot with every region's CURRENT
        state. The seed matters: the snapshot republishes only on change, so
        without it a consumer joining a quiet scene would never learn a
        region's state."""
        rows = await c.fetch(
            """
            SELECT r.id, r.name, c.slug, s.published_state
            FROM scene_regions r
            JOIN cameras c ON c.id = r.camera_id
            LEFT JOIN scene_region_status s ON s.region_id = r.id
            WHERE r.enabled
            """
        )
        regions: dict[str, dict] = {}
        for r in rows:
            regions[str(r["id"])] = {
                "slug": r["slug"],
                "state": r["published_state"],
            }
        self._scene_regions = regions
        if self._snapshot is None:
            return
        for rid, region in regions.items():
            info = await self._resolver.get(region["slug"])
            if info is not None:
                await self._snapshot.update_scene(str(info.id), info.name, rid, region["state"])

    async def _on_scene_status(self, payload: str) -> None:
        if self._snapshot is None:
            return
        try:
            data = json.loads(payload)
        except ValueError:
            return
        region_id = str(data.get("region_id"))
        region = self._scene_regions.get(region_id)
        if region is None:
            return  # region map not loaded yet / region disabled
        state = data.get("state")
        region["state"] = state
        info = await self._resolver.get(region["slug"])
        if info is not None:
            await self._snapshot.update_scene(str(info.id), info.name, region_id, state)

    def _on_notify(self, channel: str, payload: str) -> None:
        async def go():
            assert self._pool is not None and self._zones is not None
            if channel == "scene_status_changed":
                await self._on_scene_status(payload)
                return
            if channel == "face_recognition_changed":
                await self._refresh_face_threshold()
                return
            if channel == "app_settings_changed":
                await self._refresh_tunables()
                return
            async with self._pool.acquire() as c:
                if channel == "zones_changed":
                    await self._zones.refresh(c)
                elif channel == "scene_regions_changed":
                    await self._refresh_scene_regions(c)
                else:
                    await self._resolver.refresh(c)
                    # …and the illumination band, which lives on the same row and
                    # changes far more often than the row's identity does. Refreshing
                    # only the resolver here left the band on the snapshot frozen at
                    # whatever it held when this service last started: west sat at
                    # "normal" for two nights while _switch_light wrote `ir` into the
                    # very column this reads, and the consumer that arms a floodlight
                    # on darkness never saw a dark.
                    await self._refresh_light_conditions(c)

        self._notification_tasks.spawn(go())

    async def _refresh_tunables(self) -> None:
        """Re-read `reid_defaults` and rebuild the config from it.

        One loop over the catalogue, so every threshold moves together and a
        knob added to `REID_TUNABLES` is live with no change here."""
        from dataclasses import replace

        assert self._pool is not None
        raw = await self._pool.fetchval("SELECT value FROM app_settings WHERE key = $1", REID_KEY)
        self._tunables.apply(raw)
        updated = {
            name: (
                self._tunables.i(name)
                if isinstance(getattr(self._config, name), int)
                else self._tunables.f(name)
            )
            for name in REID_TUNABLES
        }
        changed = {k: v for k, v in updated.items() if getattr(self._config, k) != v}
        if not changed:
            return
        log.info("reid tunables changed live: %s", changed)
        self._config = replace(self._config, **updated)

    async def _refresh_face_threshold(self) -> None:
        """Re-read the face match gate. One holder: the finalize/resweep
        paths and the live matcher both read it through `self._config`."""
        from dataclasses import replace

        assert self._pool is not None
        row = await self._pool.fetchrow(
            "SELECT active_match_threshold AS match_threshold, active_model_key AS model_key "
            "FROM face_recognition_settings WHERE id = 1"
        )
        if row is None:
            raise RuntimeError("face_recognition_settings singleton missing")
        value = float(row["match_threshold"])
        model_key = row["model_key"] or self._config.face_embedding_model
        if (
            abs(value - self._config.reid_face_cosine_threshold) < 1e-6
            and model_key == self._config.face_embedding_model
        ):
            return
        log.info(
            "face settings changed live: threshold %.3f → %.3f, model %s → %s",
            self._config.reid_face_cosine_threshold,
            value,
            self._config.face_embedding_model,
            model_key,
        )
        # One holder now: the live matcher reads through a provider, so
        # replacing the config is all it takes.
        self._config = replace(
            self._config, reid_face_cosine_threshold=value, face_embedding_model=model_key
        )

    async def _emit_track_event(
        self,
        camera_slug: str,
        event: TrackEvent,
        timestamp_ns: int,
    ) -> None:
        assert self._pool is not None and self._zones is not None
        cam = await self._resolver.get(camera_slug)
        if cam is None:
            return
        zone = (
            self._zones.zone_meta(camera_slug, event.zone_id) if event.zone_id is not None else None
        )
        if await write_track_event(
            self._pool,
            cam.id,
            event,
            timestamp_ns,
            zone_name=zone.name if zone else None,
            zone_kind=zone.kind if zone else None,
        ):
            self._stats.incr("events")

    async def _observe(self, msg: _TracksMessage) -> None:
        # NB: do NOT early-return on an empty tracks message. An empty frame is
        # exactly the "scene just emptied" signal, and the authoritative state
        # snapshot MUST run then to publish person_count=0 / identities={}
        # — otherwise the last non-empty snapshot (someone present, recognised)
        # is the last thing a mirror ever hears, and the consumer latches it
        # forever (observed: a DIDA identity_presence badge stuck on "body" for
        # 20+ min after the person left, because the clearing frame was dropped
        # here). The per-track steps are no-ops on empty, so the only work an
        # empty frame does is the snapshot recompute, which no-ops on the
        # dedupe unless something actually changed.
        self._stats.incr("track_msgs")
        await self._retire_older_generations(msg)

        # Transitions are computed under the state lock and emitted after it
        # is released.
        pending: list[TrackEvent] = []
        async with self._state_lock:
            cam = self._state.setdefault(msg.camera_id, {})
            self._frame_clock[msg.camera_id] = (msg.timestamp_ns, time.monotonic_ns())
            # Zero-guard in case an upstream service forgot to forward frame
            # dims: zone evaluation is skipped rather than dividing by zero
            # and calling every track "outside everything".
            has_dims = msg.frame_width > 0 and msg.frame_height > 0
            zones = (
                self._zones
                if self._zones is not None and has_dims and self._zones.zones_for(msg.camera_id)
                else None
            )
            for t in msg.tracks:
                rec = continued_record(cam, msg, t)
                parked_closed = self._finalizations.parked_visit_closed(rec)
                departed_motion = None
                departed_from = None
                # A vehicle whose visit was closed when it parked, moving again:
                # that is a departure, and departures are their own visit. Drop
                # the closed record so a fresh track id and start time are
                # minted instead of reopening a row already written.
                if rec is not None and parked_closed and (t.motion_state or "active") == "active":
                    departed_motion = rec.last_motion_state
                    departed_from = rec.rest_bbox or rec.last_bbox
                    cam.pop(t.track_id, None)
                    rec = None
                    parked_closed = False
                # Where this subject was LAST tick, captured before any update —
                # the reference for the thumbnail teleport guard. None on a
                # brand-new record (no history to jump from).
                prev_bbox = rec.last_bbox if rec is not None else None
                if rec is None:
                    rec = cam[t.track_id] = open_record(msg, t)
                    if departed_motion is not None:
                        rec.last_motion_state = departed_motion
                        rec.rest_bbox = departed_from
                else:
                    note_observation(rec, msg, t)
                if has_dims:
                    self._bake_thumbnail(msg, t, rec, prev_bbox)
                if votes_on_class(msg, t):
                    rec.class_counts[t.class_id] = rec.class_counts.get(t.class_id, 0) + 1
                rec.class_names.setdefault(t.class_id, t.class_name)
                note_motion(msg, t, rec, pending, self._config.static_move_ratio)
                # Heatmap accumulator: every observation contributes one
                # bottom-centre point. Same anchor as zone evaluation so the
                # heatmap and zone counts line up. Independent of zones; the
                # accumulator is a flat in-memory grid, cost is one add.
                # class_id routes into person / vehicle / animal / other
                # buckets — the dashboard can then filter or sum.
                if has_dims:
                    self._heatmap.add(
                        msg.camera_id,
                        t.class_id,
                        (t.x1 + t.x2) / 2.0 / msg.frame_width,
                        t.y2 / msg.frame_height,
                    )
                # Born-parked tracks (never yet active) skip zone evaluation
                # entirely — see TrackState.ever_active. If one later moves,
                # membership is evaluated from that tick and a legitimate
                # zone_enter fires then.
                if zones is not None and rec.ever_active and not parked_closed:
                    self._zone_visits.note(
                        zones, msg, t, rec, pending, self._config.dwell_threshold_ms
                    )

        # Sequential await is fine — events are sparse (only on transitions);
        # the rules dispatcher fan-out happens asynchronously via Postgres
        # NOTIFY.
        for e in pending:
            await self._emit_track_event(msg.camera_id, e, msg.timestamp_ns)
        if self._snapshot is not None:
            await self._publish_snapshot(msg, cam)

    async def _retire_older_generations(self, msg: _TracksMessage) -> None:
        if not msg.epoch:
            return
        retired = False
        async with self._state_lock:
            cam = self._state.get(msg.camera_id, {})
            for tid, rec in list(cam.items()):
                if rec.epoch and rec.epoch < msg.epoch:
                    if not rec.parked_finalized:
                        self._finalizations.enqueue(msg.camera_id, tid, rec)
                    cam.pop(tid)
                    retired = True
        if retired:
            await self._finalizations.drain(self._finalize)

    def _bake_thumbnail(
        self,
        msg: _TracksMessage,
        t: TrackWire,
        rec: TrackState,
        prev_bbox: tuple[float, float, float, float] | None,
    ) -> None:
        """Bake the box-thumbnail from THIS detection's own SHM frame the
        moment it becomes the clearest active view of the track (see
        snapshot.py). Captured live, so it needs no closed recording segment
        and the box sits on the subject by construction.

        A portrait must not TELEPORT. With two people on camera, one tick of
        association slip is enough for a walking visitor at 0.8 to beat the
        seated subject's 0.5 forever — and the visit thumbnail ends up boxing
        someone else entirely (live: the guest crossing the doorway, boxed on
        Marko's seated visit). A candidate whose centre jumped more than a
        quarter of the frame since the previous observation is an id-slip, not
        a clearer view of the same subject.
        """
        fw, fh = float(msg.frame_width), float(msg.frame_height)
        if (t.motion_state or "active") != "active":
            return
        if t.confidence <= rec.best_thumb_conf + _THUMB_CONF_MARGIN:
            return
        if prev_bbox is not None:
            jump = (
                (((t.x1 + t.x2) / 2 - (prev_bbox[0] + prev_bbox[2]) / 2) / fw) ** 2
                + (((t.y1 + t.y2) / 2 - (prev_bbox[1] + prev_bbox[3]) / 2) / fh) ** 2
            ) ** 0.5
            if jump > 0.25:
                return
        jpeg = self._snapshot_baker.bake(
            msg.camera_id, msg.sequence, (t.x1 / fw, t.y1 / fh, t.x2 / fw, t.y2 / fh)
        )
        if jpeg is not None:
            rec.best_thumb_jpeg = jpeg
            rec.best_thumb_conf = t.confidence

    async def _publish_snapshot(self, msg: _TracksMessage, cam: dict[int, TrackState]) -> None:
        """The camera's authoritative state, built from the SAME picture the
        zone events came from — a consumer that mirrors it needs no sweep, no
        off-delay and no cooldown of its own."""
        info = await self._resolver.get(msg.camera_id)
        if info is None:
            return
        occupied: set[Any] = set()
        real_tracks: list[TrackWire] = []
        live_people: dict[int, TrackState] = {}
        for t in msg.tracks:
            rec = cam.get(t.track_id)
            # ever_active gates EVERY vision field, not just zones: a
            # static-clutter phantom must never report "1 person here" or raise
            # motion, and gating one field but not the others would publish a
            # self-contradicting snapshot (person_count=1 with every zone false
            # — observed on patio before this). Same gate the zone events use.
            if rec is None or not rec.ever_active:
                continue
            real_tracks.append(t)
            occupied |= set(rec.inside_zones)
            if canonical_class(t.class_id) == "person":
                live_people[t.track_id] = rec
        # Keyed by zone UUID, not name: a renamed zone must keep its key so the
        # consumer's entity/automation survives. Every zone the camera has is
        # reported, disabled ones included and always false. Filtering disabled
        # zones OUT froze them at their last value in a consumer that mirrors
        # occupancy: disable an occupied zone and its key vanished, so the
        # mirror never saw the `false` that clears it and the zone read
        # "occupied" forever.
        zones_open = {
            str(z.id): bool(z.enabled) and z.id in occupied
            for z in (self._zones.zones_for(msg.camera_id) if self._zones else [])
        }
        # Named PET/VEHICLE subjects on screen — a separate map from the
        # people's so a consumer's people-logic never sees a car as a person.
        # The name arrives ON THE WIRE: the tracker stamps non-person identity
        # at the source (identity_stamp.py — same OSNet space, same
        # MIN-over-refs + margin rule), so this is a pure read, no DB kNN here.
        object_identities: dict[str, str] = {}
        object_identity_kinds: dict[str, str] = {}
        for t in real_tracks:
            if not t.identity_gid:
                continue
            okind, _ = reference_kind_for_class(t.class_id, self._config)
            if okind is None:
                continue  # persons never body-named — defense in depth
            object_identities[t.identity_gid] = t.identity_name
            object_identity_kinds[t.identity_gid] = okind
        identities, identity_sources, identity_since = await self._people_on_screen(
            msg.camera_id, info.id, live_people
        )
        assert self._snapshot is not None
        back = await self._snapshot.update_vision(
            str(info.id),
            info.name,
            real_tracks,
            zones_open,
            msg.timestamp_ns,
            identities,
            identity_sources,
            identity_since,
            object_identities,
            object_identity_kinds,
            lens_obstructed=bool(msg.lens_obstructions),
            view_moved_ns=msg.view_moved_ns,
        )
        if back is not None:
            await self._note_liveness(back)
        await self._note_lens(info.id, msg)
        await self._note_view(info.id, msg)

    async def _seed_liveness(self, c) -> None:
        """Hand the snapshot what a restart cannot see: a `camera_offline` or a
        `camera_moved` still standing in Activity, and the ingestor's last
        minute with frames out, so a camera that went dark while we were down
        is called offline from its real silence rather than from our start."""
        assert self._snapshot is not None
        for row in await c.fetch(
            """
            SELECT c.id, c.name, ev.kind AS changed_to, ev.at AS changed_at,
                   mv.kind AS view, mv.at AS view_at,
                   (SELECT t.at FROM camera_telemetry t
                     WHERE t.camera_slug = c.slug AND t.source = 'ingestor'
                       AND (t.payload->>'frames_out')::int > 0
                     ORDER BY t.at DESC LIMIT 1) AS last_frame
              FROM cameras c
              LEFT JOIN LATERAL (
                    SELECT e.kind, e.at FROM events e
                     WHERE e.camera_id = c.id
                       AND e.kind IN ('camera_offline', 'camera_online')
                     ORDER BY e.at DESC LIMIT 1) ev ON true
              LEFT JOIN LATERAL (
                    SELECT e.kind, e.at FROM events e
                     WHERE e.camera_id = c.id
                       AND e.kind IN ('camera_moved', 'camera_returned')
                     ORDER BY e.at DESC LIMIT 1) mv ON true
             WHERE c.enabled
            """
        ):
            self._snapshot.seed(
                str(row["id"]),
                row["name"],
                offline_since=row["changed_at"] if row["changed_to"] == "camera_offline" else None,
                last_frame=row["last_frame"],
                moved_since=row["view_at"] if row["view"] == "camera_moved" else None,
            )

    async def _liveness_loop(self) -> None:
        """Call a camera that stopped delivering frames offline. Fifteen
        seconds is fine grain against the five-minute silence that decides."""
        assert self._pool is not None and self._snapshot is not None
        while not self._stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=15)
            if self._stop.is_set():
                break
            try:
                rows = await self._pool.fetch("SELECT id, name FROM cameras WHERE enabled")
                for gone in await self._snapshot.sweep({str(r["id"]): r["name"] for r in rows}):
                    await self._note_liveness(gone)
            except Exception:
                log.exception("liveness sweep failed; will retry next interval")

    async def _note_liveness(self, change: Liveness) -> None:
        """`camera_offline` / `camera_online` in Activity, once per change. An
        offline is dated to the last frame before the silence. As with the
        lens, the last written event is the state across restarts."""
        kind = "camera_online" if change.online else "camera_offline"
        since = change.since_ns if change.since_ns is not None else time.time_ns()
        assert self._pool is not None
        status = await self._pool.execute(
            """
            INSERT INTO events (camera_id, kind, at, payload)
            SELECT $1, $2, $3, $4::jsonb
             WHERE COALESCE((SELECT e.kind FROM events e
                              WHERE e.camera_id = $1
                                AND e.kind IN ('camera_offline', 'camera_online')
                              ORDER BY e.at DESC LIMIT 1), 'camera_online') <> $2
            """,
            UUID(change.camera_id),
            kind,
            datetime.fromtimestamp(since / 1e9, tz=UTC),
            "{}",
        )
        if status == "INSERT 0 1":
            log.warning("camera=%s %s since=%s", change.camera_id, kind, change.since_ns)

    async def _note_lens(self, camera_id: UUID, msg: _TracksMessage) -> None:
        """`lens_obstructed` / `lens_cleared` in Activity, once per change.
        The last written event is the state across restarts, so a restart
        neither repeats an alert nor misses a clearing that happened while
        we were down."""
        now = bool(msg.lens_obstructions)
        if self._lens_state.get(msg.camera_id) == now:
            return
        self._lens_state[msg.camera_id] = now
        kind = "lens_obstructed" if now else "lens_cleared"
        assert self._pool is not None
        status = await self._pool.execute(
            """
            INSERT INTO events (camera_id, kind, at, payload)
            SELECT $1, $2, $3, $4::jsonb
             WHERE COALESCE((SELECT e.kind FROM events e
                              WHERE e.camera_id = $1
                                AND e.kind IN ('lens_obstructed', 'lens_cleared')
                              ORDER BY e.at DESC LIMIT 1), 'lens_cleared') <> $2
            """,
            camera_id,
            kind,
            datetime.fromtimestamp(msg.timestamp_ns / 1e9, tz=UTC),
            json.dumps({"boxes": msg.lens_obstructions}),
        )
        if status == "INSERT 0 1":
            log.warning("camera=%s %s boxes=%s", msg.camera_id, kind, msg.lens_obstructions)

    async def _note_view(self, camera_id: UUID, msg: _TracksMessage) -> None:
        """`camera_moved` / `camera_returned` in Activity, once per change. A
        move is dated to when the view left, which the tracker only calls
        after it stayed away. The tracker saying nothing changes nothing."""
        if msg.view_moved_ns is None:
            return
        now = bool(msg.view_moved_ns)
        if self._view_state.get(msg.camera_id) == now:
            return
        self._view_state[msg.camera_id] = now
        kind = "camera_moved" if now else "camera_returned"
        assert self._pool is not None
        status = await self._pool.execute(
            """
            INSERT INTO events (camera_id, kind, at, payload)
            SELECT $1, $2, $3, '{}'::jsonb
             WHERE COALESCE((SELECT e.kind FROM events e
                              WHERE e.camera_id = $1
                                AND e.kind IN ('camera_moved', 'camera_returned')
                              ORDER BY e.at DESC LIMIT 1), 'camera_returned') <> $2
            """,
            camera_id,
            kind,
            datetime.fromtimestamp((msg.view_moved_ns or msg.timestamp_ns) / 1e9, tz=UTC),
        )
        if status == "INSERT 0 1":
            log.warning("camera=%s %s", msg.camera_id, kind)

    async def _people_on_screen(
        self, slug: str, camera_id: UUID, tracks: dict[int, TrackState]
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
        """Who the people still on screen are, how we know, and since when.

        Only enrolled faces can name a person for automation.
        """
        if self._live_identity is None or not tracks:
            return {}, {}, {}
        assert self._pool is not None
        async with self._pool.acquire() as conn:
            matched = await self._live_identity.resolve(conn, slug, camera_id, tracks)
        # When each of them has been here: the open episode's start, from the
        # registry's cache (never a query on this path). A verdict still
        # inside the sustain gate has no episode yet and is simply not in the
        # map — the consumer shows the presence without a since until the
        # stay earns its row.
        since = {
            str(gid): s.isoformat()
            for gid in matched
            if (s := self._presence.since_of(camera_id, gid)) is not None
        }
        # The durable layer: the same verdicts, written as presence episodes
        # so a stay survives track churn and restarts. A registry failure
        # must not cost the live snapshot.
        try:
            await self._presence.observe(camera_id, matched)
        except Exception:
            log.exception("presence observe failed — snapshot continues")
        return (
            {str(gid): name for gid, (name, _s) in matched.items()},
            {str(gid): src for gid, (_n, src) in matched.items()},
            since,
        )

    async def _cleanup_loop(self) -> None:
        """Periodically reap per-observation embedding samples older than
        the retention window, AND unlink their JPEG crop files from disk.

        CRITICAL: a finalized track's `crop_path`/`face_crop_path` is a COPY
        of its best sample's path string — both point at the SAME file. So
        before unlinking a deleted sample's crop we must check no surviving
        track still references it, otherwise the Identities UI ends up with
        live tracks pointing at deleted files ("no thumbnail"). We delete the
        rows first, then unlink only the files no track references.

        `tracks.embedding`/`tracks.face_embedding` carry the canonical
        vectors for re-ID, so dropping the sample rows never hurts matching."""
        assert self._pool is not None
        from pathlib import Path

        media_root = Path(self._config.media_path)
        interval = self._config.samples_cleanup_interval_s
        retention_days = self._config.samples_retention_days
        # Small initial delay so cleanup doesn't fight startup migrations.
        await asyncio.sleep(min(30, interval))
        while True:
            try:
                async with self._pool.acquire() as conn:
                    rows = await conn.fetch(
                        """
                        DELETE FROM track_embedding_samples
                        WHERE captured_at < now() - make_interval(days => $1)
                        RETURNING crop_path, face_crop_path
                        """,
                        retention_days,
                    )
                    n = len(rows)
                    crops = {r["crop_path"] for r in rows if r["crop_path"]}
                    faces = {r["face_crop_path"] for r in rows if r["face_crop_path"]}
                    # Keep any file a surviving track still points at.
                    if crops:
                        kept = await conn.fetch(
                            "SELECT DISTINCT crop_path FROM tracks WHERE crop_path = ANY($1)",
                            list(crops),
                        )
                        crops -= {r["crop_path"] for r in kept}
                    if faces:
                        kept = await conn.fetch(
                            "SELECT DISTINCT face_crop_path FROM tracks WHERE face_crop_path = ANY($1)",
                            list(faces),
                        )
                        faces -= {r["face_crop_path"] for r in kept}
                unlinked = 0
                for rel in crops | faces:
                    try:
                        (media_root / rel).unlink(missing_ok=True)
                        unlinked += 1
                    except Exception:
                        log.exception("failed to unlink crop %s", rel)
                if n > 0:
                    log.info(
                        "samples cleanup: deleted %d rows (>%dd old), unlinked %d unreferenced crop files",
                        n,
                        retention_days,
                        unlinked,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("samples cleanup failed; will retry next interval")
            await asyncio.sleep(interval)

    async def _reid_resweep_loop(self) -> None:
        """Catch face matches the one-shot finalize re-ID missed.

        re-ID runs once, at finalize. But the embedder writes a track's
        `face_embedding` asynchronously, and an operator can enrol a reference
        face long after a person was first seen -- in both cases the anonymous
        track never gets a chance to link. This loop periodically re-matches
        recent anonymous PERSON faces against every named identity's curated
        face evidence (enrolled reference photos + the identity's canonical
        face_embedding) and links any within `reid_face_cosine_threshold` --
        the exact decision finalize would have made. Face is the only signal
        allowed to assign a cross-session identity, so this never touches body
        clustering and can't trigger the over-merge vortex."""
        assert self._pool is not None
        interval = self._config.reid_resweep_interval_s
        if interval <= 0:
            return
        await asyncio.sleep(min(45, interval))  # let startup settle first
        while True:
            try:
                linked = await self._reid_resweep_once()
                if linked:
                    log.info(
                        "reid resweep: linked %d anonymous face track(s) to named identities",
                        linked,
                    )
                ref_linked = await self._reid_body_reference_resweep_once()
                if ref_linked:
                    log.info(
                        "reid resweep: body-reference linked %d anonymous "
                        "pet/vehicle track(s) to enrolled identities",
                        ref_linked,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("reid resweep failed; will retry next interval")
            await asyncio.sleep(interval)

    async def _mark_face_verified(self, conn, track_id: UUID) -> None:
        await conn.execute(
            f"""
            UPDATE tracks t SET face_verified = true
             WHERE t.id = $4::uuid AND t.class_id = 0 AND EXISTS (
                 SELECT 1 FROM track_embedding_samples s
                  WHERE s.track_id = t.id AND {ELIGIBLE_FACE})
            """,  # noqa: S608
            *face_args(self._config),
            track_id,
        )

    async def _reid_resweep_once(self) -> int:
        assert self._pool is not None
        async with self._pool.acquire() as conn:
            candidates = await conn.fetch(
                f"""
                WITH named_face AS ({ENROLLED_FACES}),
                anon_faces AS (
                    SELECT t.id AS track_id, s.face_embedding
                    FROM tracks t
                    JOIN track_embedding_samples s ON s.track_id = t.id
                    LEFT JOIN identity_labels l ON l.global_id = t.global_id
                    WHERE l.global_id IS NULL AND t.class_id = 0
                      AND {ELIGIBLE_FACE}
                      AND t.started_at > now() - make_interval(days => $4::int)
                ),
                best AS (
                    SELECT track_id, named_gid, dist,
                           ROW_NUMBER() OVER (PARTITION BY track_id ORDER BY dist ASC) AS rn,
                           -- The next identity's distance, so the caller can
                           -- ask the same question finalize asks: not who is
                           -- nearest, but whether anybody else is just as near.
                           LEAD(dist) OVER (PARTITION BY track_id ORDER BY dist ASC) AS next_dist
                    FROM (
                        SELECT af.track_id, nf.global_id AS named_gid,
                               MIN(nf.face_embedding <=> af.face_embedding) AS dist
                        FROM anon_faces af CROSS JOIN named_face nf
                        GROUP BY af.track_id, nf.global_id
                    ) per_identity
                )
                SELECT track_id, named_gid, dist, next_dist
                FROM best WHERE rn = 1 AND dist < $5::float8
                """,  # noqa: S608
                *face_args(self._config),
                self._config.reid_window_days,
                self._config.reid_face_cosine_threshold,
            )
            # One rule, asked here rather than answered again. This pass used
            # to take the nearest identity under threshold and nothing else,
            # so it named the tracks finalize had already refused to name for
            # exactly the reason it refused them.
            keep = []
            for c in candidates:
                if survives_rivals(c["named_gid"], c["dist"], c["next_dist"]):
                    keep.append(c)
                else:
                    log.info(
                        "late face link declined for track %s: nearest %.3f and "
                        "another identity at %.3f",
                        c["track_id"],
                        c["dist"],
                        c["next_dist"] if c["next_dist"] is not None else -1.0,
                    )
            if not keep:
                return 0
            rows = await conn.fetch(
                f"""
                UPDATE tracks t
                SET global_id = b.named_gid,
                    identity_source = 'face',
                    face_verified = true,
                    -- Late-link also extends retention to the identity's tier.
                    -- Finalize set retain_until using the track's gid AT THAT
                    -- time (anonymous → 30d); now that we've linked it to a
                    -- named/reference-enrolled identity, bump it to 60/90d so a
                    -- genuine sighting isn't pruned at the anonymous deadline.
                    -- GREATEST() never shrinks an existing deadline.
                    retain_until = GREATEST(
                        COALESCE(t.retain_until, t.ended_at, now()),
                        COALESCE(t.ended_at, now()) + (
                            {tier_sql("b.named_gid")}
                        )
                    )
                FROM (SELECT unnest($4::uuid[]) AS track_id,
                             unnest($5::uuid[]) AS named_gid) b
                WHERE t.id = b.track_id AND t.class_id = 0
                  AND NOT EXISTS (SELECT 1 FROM identity_labels l WHERE l.global_id = t.global_id)
                  AND EXISTS (
                      SELECT 1 FROM track_embedding_samples s
                       WHERE s.track_id = t.id AND {ELIGIBLE_FACE})
                RETURNING t.id
                """,  # noqa: S608
                *face_args(self._config),
                [c["track_id"] for c in keep],
                [c["named_gid"] for c in keep],
            )
        return len(rows)

    async def _reid_body_reference_resweep_once(self) -> int:
        """Link anonymous PET tracks to an operator-enrolled reference.

        Finalize's body-reference match only fires for tracks finalized AFTER the
        reference was enrolled, but the usual flow is the reverse — you enrol Lumi
        from an existing sighting — so this pass re-runs the same rule over recent
        still-anonymous pet tracks. Identical logic to finalize: MIN over the
        identity's reference photos, adopt the nearest identity only when under
        the threshold AND clearly closer than the runner-up by the margin.
        Person tracks are untouched (face-only), and so are vehicles — see
        `reference_kind_for_class` for the measurement that ended appearance
        naming of cars. A reference-matched track gets the 90-day retention a
        named+enrolled identity warrants."""
        assert self._pool is not None
        pet_thr = self._config.reid_body_reference_pet_threshold
        if pet_thr <= 0:
            return 0
        pet_ids = [int(c) for c in PET_GROUP]
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH anon AS (
                    SELECT t.id, t.embedding, t.class_id, t.ended_at
                    FROM tracks t
                    LEFT JOIN identity_labels l ON l.global_id = t.global_id
                    WHERE l.global_id IS NULL
                      AND t.embedding IS NOT NULL
                      AND t.class_id = ANY($1::int[])
                      AND t.started_at > now() - make_interval(days => $2)
                ),
                dists AS (
                    -- COALESCE(match_kind, kind): the POOL, decoupled from the
                    -- display taxonomy (migration 066 — the mower is kind
                    -- 'object' for the operator but matches in the pet pool
                    -- because the detector calls it a dog).
                    SELECT a.id AS track_id, a.ended_at,
                           il.global_id AS cand_gid,
                           MIN(rp.body_embedding <=> a.embedding) AS dist
                    FROM anon a
                    JOIN identity_labels il
                      ON COALESCE(il.match_kind, il.kind) = 'pet'
                    JOIN identity_reference_photos rp
                      ON rp.global_id = il.global_id AND rp.body_embedding IS NOT NULL
                    GROUP BY a.id, a.ended_at, il.global_id
                ),
                ranked AS (
                    SELECT track_id, ended_at, cand_gid, dist,
                           ROW_NUMBER() OVER (PARTITION BY track_id ORDER BY dist) AS rn,
                           LEAD(dist) OVER (PARTITION BY track_id ORDER BY dist) AS runner
                    FROM dists
                ),
                winners AS (
                    SELECT track_id, cand_gid, dist
                    FROM ranked
                    WHERE rn = 1
                      AND dist < $3::float8
                      AND (runner IS NULL OR (runner - dist) >= $4::float8)
                )
                UPDATE tracks t
                SET global_id = w.cand_gid,
                    identity_source = 'body',
                    retain_until = GREATEST(
                        COALESCE(t.retain_until, t.ended_at, now()),
                        COALESCE(t.ended_at, now()) + $5::interval
                    )
                FROM winners w
                WHERE t.id = w.track_id
                RETURNING t.id
                """,
                pet_ids,
                self._config.reid_window_days,
                pet_thr,
                self._config.reid_body_reference_margin,
                ENROLLED,
            )
        return len(rows)

    async def _state_heartbeat_loop(self) -> None:
        """Re-publish every camera's current state snapshot on a slow cadence so
        a mirror (DIDA) that connects or restarts during a quiet stretch
        self-corrects within one interval — see StateSnapshotPublisher
        .republish_all. 60 s trades a handful of idempotent messages a minute
        for never leaving a consumer latched on stale presence/zones."""
        if self._snapshot is None:
            return
        while not self._stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=60)
            if self._stop.is_set():
                break
            try:
                await self._snapshot.republish_all()
            except Exception:
                log.exception("state heartbeat failed; will retry next interval")

    async def _heatmap_flush_loop(self) -> None:
        """Periodic flush of in-memory heatmap counts into heatmap_daily.
        30s default is the unflushed loss window — small enough that a
        crash doesn't visibly distort a multi-day rollup, large enough
        that under heavy traffic we batch many adds per UPSERT."""
        from baba_event_manager.heatmap import flush_to_db

        interval = 30.0
        # Tiny startup delay so we don't race the first observations.
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        while True:
            buckets: dict = {}
            try:
                buckets = self._heatmap.drain()
                if buckets and self._pool is not None:
                    slug_map = await self._resolver.slug_to_id_map()
                    await flush_to_db(self._pool, buckets, slug_map)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Merge the drained window back so it's actually "kept for next
                # interval" — drain() already emptied the accumulator, so
                # without this the counts would be lost on any flush error.
                if buckets:
                    self._heatmap.merge(buckets)
                log.exception("heatmap flush failed; counts merged back for next interval")
            await asyncio.sleep(interval)

    async def _parked_loop(self) -> None:
        """Every half minute, refresh which named vehicle stands in which place
        and fold it into the state snapshots.

        A loop rather than an event hook, because the fact it reports has no
        single event: the place fills on a scene transition, but the NAME
        arrives minutes later when the plate sweep renames the track — with no
        message on the bus. Thirty seconds is far under the time a car spends
        parked, and the snapshot only republishes on change.
        """
        assert self._pool is not None and self._snapshot is not None
        while True:
            try:
                await self._snapshot.update_parked(await parked_assignments(self._pool))
            except Exception:
                log.exception("parked refresh failed — continuing")
            await asyncio.sleep(30)

    async def _presence_loop(self) -> None:
        """Close presence episodes whose person has measurably left."""
        while True:
            try:
                await self._presence.sweep()
            except Exception:
                log.exception("presence sweep failed — continuing")
            await asyncio.sleep(30)

    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            await self._sweep_once()

    async def _sweep_once(self) -> None:
        mono_ns = time.monotonic_ns()
        timeout_ns = self._config.track_timeout_ms * 1_000_000
        async with self._state_lock:
            for camera, tracks in self._state.items():
                if not tracks:
                    continue
                # Where the camera's frame clock stands now: its newest frame
                # plus the time gone since. A camera that fell silent thus
                # still ages its tracks. State that arrived without a frame
                # (restored) starts the clock at its newest track.
                frame_ns, at_mono_ns = self._frame_clock.setdefault(
                    camera, (max(rec.last_seen_ns for rec in tracks.values()), mono_ns)
                )
                now_ns = frame_ns + (mono_ns - at_mono_ns)
                for local_id, rec in list(tracks.items()):
                    if now_ns - rec.last_seen_ns > timeout_ns:
                        if not rec.parked_finalized:
                            self._finalizations.enqueue(camera, local_id, rec)
                        tracks.pop(local_id)
                    elif rec.park_finalize_due:
                        rec.park_finalize_due = False
                        self._finalizations.enqueue(camera, local_id, rec, parked=True)
        await self._finalizations.drain(self._finalize)

    async def _finalize_all_pending(self) -> None:
        async with self._state_lock:
            for camera, tracks in self._state.items():
                for local_id, rec in tracks.items():
                    if not rec.parked_finalized:
                        self._finalizations.enqueue(camera, local_id, rec)
            self._state.clear()
        await self._finalizations.finish(self._finalize)

    async def _record_suppressed(self, local_tid: int, rec: TrackState, closed: _Closed) -> None:
        assert self._pool is not None
        inserted = await self._pool.fetchval(
            """
            INSERT INTO tracks_all (id, camera_id, local_track_id, class_id, class_name,
                                    started_at, ended_at, n_observations,
                                    ever_active, came_to_rest, suppressed_reason,
                                    retain_until)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11,
                    $7::timestamptz + $12::interval)
            ON CONFLICT (id) DO NOTHING RETURNING id
            """,
            rec.db_track_id,
            closed.cam.id,
            local_tid,
            rec.class_id,
            rec.class_name,
            closed.started_at,
            closed.ended_at,
            rec.n_observations,
            rec.ever_active,
            rec.came_to_rest,
            closed.hidden_by,
            ANONYMOUS,
        )
        if inserted is not None:
            self._stats.incr("tracks_suppressed")

    async def _close_zones(self, cam_slug: str, local_tid: int, rec: TrackState) -> None:
        if not rec.inside_zones:
            return
        for event in open_zone_exits(local_tid, rec):
            await self._emit_track_event(cam_slug, event, rec.last_seen_ns)
        leave_all_zones(rec)

    async def _classify(self, cam_slug: str, local_tid: int, rec: TrackState) -> _Closed | None:
        """Whether the track existed, what it was, and which gate, if any,
        hides it. None when there is nothing to file."""
        # A visit spans first appearance → last EVIDENCE. Coasted frames are
        # emission, not presence (see TrackState.last_evidence_ns).
        end_ns = rec.last_evidence_ns or rec.last_seen_ns
        lifetime_ms = (end_ns - rec.first_seen_ns) // 1_000_000

        # Existence floor. Not a filter over subjects but over whether there
        # was one: a single detection that flickers for under a second and
        # five observations is the detector twitching, and it has no visit to
        # record. It is counted, though — every other way a track can fail to
        # reach the record now leaves a row, so this one must at least leave a
        # number, or the next "did the camera see anything" is guesswork again.
        if (
            lifetime_ms < self._config.min_track_lifetime_ms
            or rec.n_observations < self._config.min_observations
        ):
            self._stats.incr("below_existence_floor")
            return None

        cam = await self._resolver.get(cam_slug)
        if cam is None:
            log.warning("finalize: unknown camera slug %s — dropping", cam_slug)
            return None

        # Majority-vote class for the track. The detector flips between
        # similar classes (typically car↔truck) frame-to-frame on the same
        # physical object; using the *mode* over the lifetime stabilises this.
        # Decided ahead of both gates, because each of them asks what this
        # track IS and the last frame's label is the one answer none of them
        # should be given.
        if rec.class_counts:
            best_id = max(rec.class_counts, key=lambda k: rec.class_counts[k])
            rec.class_id = best_id
            rec.class_name = rec.class_names.get(best_id, rec.class_name)
        is_person = (rec.class_name or "").lower() == "person"

        movement_px = travel_px(rec)
        hidden_by = self._zone_verdict(
            cam_slug, local_tid, rec, is_person, lifetime_ms
        ) or self._static_verdict(cam_slug, local_tid, rec, is_person, lifetime_ms, movement_px)
        return _Closed(
            cam=cam,
            start_ns=rec.first_seen_ns,
            end_ns=end_ns,
            movement_px=movement_px,
            # Forensic record: how the vote went, by class name.
            class_votes={
                rec.class_names.get(cid, str(cid)): n for cid, n in rec.class_counts.items()
            },
            hidden_by=hidden_by,
        )

    def _zone_verdict(
        self, cam_slug: str, local_tid: int, rec: TrackState, is_person: bool, lifetime_ms: int
    ) -> str | None:
        """Zones are how the operator declares "I care about this region";
        everything outside is noise from their POV.

        • camera has NO (valid) zones → the WHOLE FRAME is one implicit zone:
          show all activity. A new camera shouldn't silently show nothing until
          the operator draws a polygon. Zones are a refinement (focus a region,
          set dwell, label, attach rules), not a prerequisite.
        • camera HAS zones, track touched at least one + sustained dwell → fire.
        • camera HAS zones, track touched none → hide (e.g. a car on the road
          in the corner of a camera whose only zone is the driveway). The
          operator opted into region gating by drawing one.
        • camera HAS zones, track crossed a zone but never cleared any
          `min_dwell_ms` → hide (parity with the zone_enter/exit pair; kills
          2-second drive-through spam once a sensible dwell is set).
        • the track is a PERSON → neither gate applies; see `zone_gate_verdict`.
          Zones shape what a camera reports about traffic, not whether it
          reports people.

        A verdict hides the track from the timeline and writes it anyway: see
        `_record_suppressed`.
        """
        if self._zones is None or not self._zones.zones_for(cam_slug):
            return None
        verdict = zone_gate_verdict(
            rec.touched_zone, rec.ever_enter_fired, rec.parked_finalized, is_person
        )
        if verdict is not None:
            log.info(
                "suppressed %s cam=%s tid=%s class=%s lifetime=%dms — recorded, "
                "hidden from the timeline%s",
                verdict,
                cam_slug,
                local_tid,
                rec.class_name,
                lifetime_ms,
                "; run the event-manager at DEBUG for the per-zone reason "
                "(min_confidence / min_area_pct / gate)"
                if verdict == "off-zone"
                else "",
            )
        return verdict

    def _static_verdict(
        self,
        cam_slug: str,
        local_tid: int,
        rec: TrackState,
        is_person: bool,
        lifetime_ms: int,
        movement_px: float,
    ) -> str | None:
        """How far did the bbox centre travel relative to the OBJECT'S OWN
        size? A parked car has near-zero displacement and would otherwise spawn
        a track and a clip every time the tracker drops and reacquires it."""
        movement_ratio = travel_ratio(rec)
        # People are exempt. A person who sits down scores the same 0.1-0.3 as
        # a parked car (measured on the patio: ratio 0.12 over a 472px
        # diagonal), so applying this to `person` discards exactly the subject
        # the system must never lose. The cost asymmetry is absolute: a
        # duplicate person track is clutter, a missing one is a failed NVR.
        if (
            is_person
            or self._config.static_move_ratio <= 0
            or movement_ratio >= self._config.static_move_ratio
        ):
            return None
        log.info(
            "suppressed static cam=%s tid=%s class=%s lifetime=%dms "
            "move=%.1fpx ratio=%.2f — recorded, hidden from the timeline",
            cam_slug,
            local_tid,
            rec.class_name,
            lifetime_ms,
            movement_px,
            movement_ratio,
        )
        return "static"

    async def _finalize(self, cam_slug: str, local_tid: int, rec: TrackState) -> None:
        self._stats.incr("finalize_calls")
        await self._close_zones(cam_slug, local_tid, rec)
        closed = await self._classify(cam_slug, local_tid, rec)
        if closed is None:
            return
        if closed.hidden_by is not None:
            await self._record_suppressed(local_tid, rec, closed)
            return

        track_id = rec.db_track_id
        rel_path = await self._thumbnail(cam_slug, closed, rec, track_id)
        assert self._pool is not None
        async with self._pool.acquire() as conn:  # noqa: SIM117 (kept nested on purpose)
            async with conn.transaction():
                n_samples = await self._persist_track(
                    conn, closed, local_tid, rec, track_id, rel_path
                )
                if n_samples is None:
                    return
                naming = await name_track(
                    conn,
                    self._config,
                    cam_slug,
                    closed.cam.id,
                    local_tid,
                    rec.class_id,
                    track_id,
                    n_samples > 0,
                )
                await self._file_naming(conn, track_id, naming)
                await self._publish_finalized(conn, closed, rec, track_id)

        log.info(
            "finalized cam=%s tid=%s class=%s duration=%dms n=%d move=%.1fpx "
            "votes=%s thumb=%s emb_samples=%d emb_set=%s reid=%s%s%s gid=%s",
            cam_slug,
            local_tid,
            rec.class_name,
            closed.lifetime_ms,
            rec.n_observations,
            closed.movement_px,
            closed.class_votes,
            rel_path or "—",
            n_samples,
            "yes" if n_samples else "no",
            naming.decision,
            f"(dist={naming.dist:.3f})" if naming.dist is not None else "",
            "[face]" if naming.face else ("[body]" if naming.body_cluster else ""),
            str(naming.global_id)[:8],
        )

    async def _thumbnail(
        self, cam_slug: str, closed: _Closed, rec: TrackState, track_id: UUID
    ) -> str | None:
        """Best-effort, before the DB write. Primary: the box-baked JPEG captured
        live from the clearest detection's own SHM frame (snapshot.py) — box on
        the subject by construction. Fallbacks (no box): a recording frame at the
        track midpoint, then a live go2rtc snapshot."""
        rel_path: str | None = None
        if rec.best_thumb_jpeg is not None:
            rel_path = self._thumbs.save_jpeg(str(track_id), rec.best_thumb_jpeg)
        if rel_path is None:
            try:
                mid_ns = (closed.start_ns + closed.end_ns) // 2
                mid_dt = datetime.fromtimestamp(mid_ns / 1e9, tz=UTC)
                assert self._pool is not None
                async with self._pool.acquire() as conn:
                    seg = await conn.fetchrow(
                        """
                        SELECT path, started_at FROM recordings
                        WHERE camera_id = $1
                          AND ended_at IS NOT NULL
                          AND started_at <= $2 AND $2 < ended_at
                        ORDER BY started_at DESC LIMIT 1
                        """,
                        closed.cam.id,
                        mid_dt,
                    )
                if seg is not None:
                    offset = (mid_dt - seg["started_at"]).total_seconds()
                    rel_path = await self._thumbs.from_recording(str(track_id), seg["path"], offset)
            except Exception:
                log.exception("recording-based thumbnail failed")
        if rel_path is None:
            rel_path = await self._thumbs.from_live_snapshot(cam_slug, str(track_id))
        return rel_path

    async def _persist_track(
        self,
        conn,
        closed: _Closed,
        local_tid: int,
        rec: TrackState,
        track_id: UUID,
        rel_path: str | None,
    ) -> int | None:
        """The track row, the embedding samples it claims and its canonical
        body and face embeddings. Returns how many samples it holds."""
        inserted = await conn.fetchval(
            """
            INSERT INTO tracks_all (id, camera_id, local_track_id, class_id, class_name,
                                started_at, ended_at, n_observations, thumbnail_path,
                                ever_active, came_to_rest)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            ON CONFLICT (id) DO NOTHING RETURNING id
            """,
            track_id,
            closed.cam.id,
            local_tid,
            rec.class_id,
            rec.class_name,
            closed.started_at,
            closed.ended_at,
            rec.n_observations,
            rel_path,
            rec.ever_active,
            rec.came_to_rest,
        )
        if inserted is None:
            return None
        # Claim every embedding sample produced during this track's
        # lifetime (camera + local_track_id, within ±2s of the
        # finalized track window). The padding absorbs the small
        # delay between observation and the embedder's INSERT.
        await conn.execute(
            """
            UPDATE track_embedding_samples
            SET track_id = $1
            WHERE camera_id = $2
              AND local_track_id = ANY($3::int[])
              AND track_id IS NULL
              AND captured_at BETWEEN $4 AND $5
            """,
            track_id,
            closed.cam.id,
            sorted(rec.previous_ids | {local_tid}),
            closed.started_at - _CLAIM_WINDOW_SLACK,
            closed.ended_at + _CLAIM_WINDOW_SLACK,
        )
        # Copy the highest-confidence sample's embedding into the
        # canonical `tracks.embedding` slot. Done in pure SQL so we
        # never have to hand the vector through Python — asyncpg
        # has no native pgvector codec and we'd otherwise need the
        # pgvector library's `register_vector()` setup.
        n_total = await conn.fetchval(
            "SELECT COUNT(*) FROM track_embedding_samples WHERE track_id = $1",
            track_id,
        )
        if n_total:
            # Body side: best by confidence supplies canonical body embedding +
            # display crop. Face side: best *that has a face_embedding* supplies
            # the canonical face embedding + face crop. They come from different
            # samples and are ranked by DIFFERENT numbers, which is the whole
            # point — and they are two statements, because the face pick finds
            # no row for a track without a face, which is every vehicle, and one
            # joined statement dropped the body pick along with it.
            await conn.execute(
                """
                UPDATE tracks SET
                    embedding = body_best.embedding,
                    crop_path = body_best.crop_path
                FROM (
                    SELECT embedding, crop_path
                    FROM track_embedding_samples
                    WHERE track_id = $1
                    -- Confidence says nothing about what is in the
                    -- frame. A vehicle that came to rest
                    -- overlapping its neighbour takes its sharpest
                    -- crops exactly there — the same resting box
                    -- that read the neighbour's plate embeds the
                    -- neighbour just as willingly. So for a vehicle
                    -- a moving sample wins outright; a resting one
                    -- still qualifies when the whole track was one.
                    -- A person's stillness is presence, so only
                    -- vehicles are sorted this way.
                    ORDER BY ($2::bool AND at_rest IS TRUE) ASC,
                             confidence DESC
                    LIMIT 1
                ) AS body_best
                WHERE tracks.id = $1
                """,
                track_id,
                rec.class_id in VEHICLE_GROUP,
            )
            await set_canonical_face(conn, track_id, self._config.face_embedding_model)
        return n_total

    async def _file_naming(self, conn, track_id: UUID, naming: Naming) -> None:
        """Write who the track is: the identity, what decided it, how long the
        row is kept, and the audit trail behind an automatic name."""
        face = naming.face
        if face is not None and face["global_id"] is None and face.get("id"):
            # A pre-re-ID neighbour lent its own id as the identity; it takes
            # that identity too.
            await conn.execute(
                "UPDATE tracks SET global_id = $1 WHERE id = $2", face["id"], face["id"]
            )
        await conn.execute(
            f"""
            UPDATE tracks
            SET global_id = $1,
                identity_source = $3,
                retain_until = ended_at + (
                    {tier_sql("$1")}
                )
            WHERE id = $2
            """,  # noqa: S608
            naming.global_id,
            track_id,
            # What actually decided this name, so a place can report its
            # evidence instead of inferring it from a plate string.
            naming.source,
        )
        if naming.decision == "match":
            self._stats.incr("reid_match")
            if face is None:
                self._stats.incr("reid_body_cluster")
        elif naming.decision == "new":
            self._stats.incr("reid_new")

        # Audit-log auto-matches: gives the UI a live NOTIFY and a record of
        # where each sighting was identified — 'face' (cross-session, named or
        # anonymous) or 'body' (anonymous same-day same-camera cluster).
        # face_verified is set ONLY for face matches.
        if naming.decision == "match" and naming.dist is not None:
            if face is not None:
                modality = "face"
                threshold = self._config.reid_face_cosine_threshold
                source = face["source"]
            else:
                modality = "body"
                threshold = self._config.reid_body_cluster_threshold
                source = "body-cluster"
            await conn.execute(
                "INSERT INTO identity_audit (user_id, op, payload) VALUES (NULL, 'auto_match', $1::jsonb)",
                json.dumps(
                    {
                        "gid": str(naming.global_id),
                        "track_id": str(track_id),
                        "dist": round(naming.dist, 4),
                        "threshold": threshold,
                        "source": source,
                        "modality": modality,
                    }
                ),
            )
            if face is not None:
                await self._mark_face_verified(conn, track_id)

    async def _publish_finalized(
        self, conn, closed: _Closed, rec: TrackState, track_id: UUID
    ) -> None:
        await conn.execute(
            """
            INSERT INTO events (camera_id, track_id, kind, at, payload)
            VALUES ($1, $2, 'track_finalized', $3,
                    jsonb_build_object(
                      'class_id', $4::int,
                      'class_name', $5::text,
                      'duration_ms', $6::int,
                      'n_observations', $7::int,
                      'max_confidence', $8::double precision,
                      'movement_px', $9::double precision,
                      'class_votes', $10::jsonb,
                      'last_bbox', jsonb_build_object(
                        'x1', $11::double precision, 'y1', $12::double precision,
                        'x2', $13::double precision, 'y2', $14::double precision
                      )
                    ))
            """,
            closed.cam.id,
            track_id,
            closed.ended_at,
            rec.class_id,
            rec.class_name,
            closed.lifetime_ms,
            rec.n_observations,
            rec.max_confidence,
            closed.movement_px,
            json.dumps(closed.class_votes),
            rec.last_bbox[0],
            rec.last_bbox[1],
            rec.last_bbox[2],
            rec.last_bbox[3],
        )


async def _run() -> None:
    config = EventManagerConfig.from_env()
    await EventManager(config).run()


def main() -> None:
    setup_logging("event-manager")
    run_service(_run())


if __name__ == "__main__":
    main()
