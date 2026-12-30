"""Per-track motion state: active, stationary or parked, from centroid
stillness alone and independent of which library does the association."""

from __future__ import annotations

from typing import Any

from baba_core.detection_gate import bbox_iou

# The codes the embedder and event-manager branch on, carried on the wire.
MOTION_ACTIVE = "active"
MOTION_STATIONARY = "stationary"
MOTION_PARKED = "parked"


def _trim_history(st: dict[str, Any], cutoff: int) -> None:
    if len(st["history"]) > 2:
        i = 0
        while i + 1 < len(st["history"]) and st["history"][i][0] < cutoff:
            i += 1
        if i > 0:
            st["history"] = st["history"][i:]


def _update_move_streak(st: dict[str, Any], cx: float, cy: float, thr: float) -> None:
    """Demotion signal. The window max-extent is the wrong measure for
    leaving stillness: a detector that alternates between two box
    hypotheses on a static object (tall/short crop of the same clutter
    phantom) keeps the extent permanently above threshold and flaps
    parked↔active forever. Instead measure the CURRENT position against
    the window median (the dominant pose) and require the excursion to
    be sustained: a 1-2 frame hypothesis flip resets the streak, while
    genuine departure drifts monotonically and demotes ~1 s later —
    an acceptable delay on unpark alerts for flap-free stillness."""
    xs = [p[1] for p in st["history"]]
    ys = [p[2] for p in st["history"]]
    med_x = sorted(xs)[len(xs) // 2]
    med_y = sorted(ys)[len(ys) // 2]
    off_median = ((cx - med_x) ** 2 + (cy - med_y) ** 2) ** 0.5
    if off_median > thr * 2.0:
        st["move_streak"] = st.get("move_streak", 0) + 1
    else:
        st["move_streak"] = 0


def _window_displacement(history: list[tuple[int, float, float]]) -> float:
    """Centroid travel (max extent) over the rolling window, tolerating ONE
    outlier frame.

    An occlusion glitch — a pillar momentarily splitting a parked car so the
    detector boxes only the visible half — throws a single wild centroid into
    the window. With a plain max-extent measure that one frame inflates the
    displacement for the whole window: it blocks promotion to `stationary`
    for 8 s AND demotes an already-parked object, so a glitch every ~10 s
    keeps the state machine churning forever (live incident: shed carport car
    stuck cycling `STATIONARY 3s`). Dropping the single point farthest from
    the window median and taking the tighter extent ignores lone glitches;
    real movement spans consecutive frames and still registers fully."""
    if len(history) < 2:
        return 0.0
    xs = [p[1] for p in history]
    ys = [p[2] for p in history]

    def extent(ix: list[int]) -> float:
        exs = [xs[i] for i in ix]
        eys = [ys[i] for i in ix]
        dx = max(exs) - min(exs)
        dy = max(eys) - min(eys)
        return (dx * dx + dy * dy) ** 0.5

    all_ix = list(range(len(history)))
    full = extent(all_ix)
    if len(history) < 5:
        return full
    sx = sorted(xs)
    sy = sorted(ys)
    mx = sx[len(sx) // 2]
    my = sy[len(sy) // 2]
    worst = max(all_ix, key=lambda i: (xs[i] - mx) ** 2 + (ys[i] - my) ** 2)
    trimmed = extent([i for i in all_ix if i != worst])
    return min(full, trimmed)


class MotionTracker:
    """Per-camera motion state for every track_id we've seen.

    Same state machine as the previous ByteTrack-backed implementation:
    centroid history kept inside a `static_window_ms` rolling window,
    promote to `stationary` when max displacement stays under an
    OBJECT-RELATIVE radius, promote to `parked` after `park_threshold_ms`
    of continued stillness, demote back to `active` on a 2×radius
    movement (hysteresis keeps a parked car parked across bbox jitter).

    The stillness radius is `static_move_ratio × bbox_diagonal` (floored
    at `static_move_min_px`), recomputed per update from the object's
    current size. A fixed pixel threshold couldn't fit both a 400px car
    and a 60px distant one, and moved with each camera's resolution;
    scaling to the object makes it resolution-independent.

    Birth-suppression (parked ghosts): detector confidence on a static
    object flickers around the threshold, so Norfair kills and respawns
    the track every few seconds — and each respawn used to be born
    `active`, re-announcing the same motionless object forever (patio
    2026-07-13: table clutter read as "person" produced an endless
    object_parked/zone-event stream on an empty terrace). We remember
    the bbox of every stationary/parked track for `_GHOST_TTL_MS` past
    its last still sighting; a newborn track whose first bbox
    IoU-matches a same-class ghost is born `parked` (inheriting the
    ghost's stillness timer) instead of starting `active`. A genuinely new object cannot
    materialise at IoU≥0.5 inside a parked ghost without approaching
    on camera first — and even a wrongly inherited track promotes back
    to `active` on its first real movement, so recall on live subjects
    is untouched.
    """

    _GC_GRACE_MS = 60_000
    # Measured 2026-07-28: under night IR the detector loses a parked car for
    # minutes to an hour at a stretch (longest observed gap 52 min), so a five
    # minute ghost expired long before each rebirth and the standing car was
    # re-announced as a fresh arrival all night. Two hours covers the longest
    # measured dropout with headroom; the standing object refreshes its ghost
    # on every still sighting, so this is per-gap, not per-night.
    _GHOST_TTL_MS = 7_200_000
    # How long a spot's "something arrived here under its own power" survives
    # the subject that earned it.
    #
    # The flag used to be a bare bool on the ghost, inherited by whatever was
    # born on that spot next — and a track that inherited it wrote it straight
    # back into the ghost it left behind. So a corner that produces a static
    # false positive kept renewing a stranger's provenance for ever: measured
    # on patio, three tracks that travelled 2.3, 0.7 and 2.0 px against box
    # diagonals of 114-202 px, all carrying `ever_active`, on a spot with
    # 10,282 births and 3,587 banked movers. Two consequences, both live: the
    # phantom passed the gate that reports a person to DIDA and turned the
    # radio on over an empty terrace, and a spot with a banked mover is one
    # the phantom registry may never suppress.
    #
    # A track may still INHERIT the flag — a seated person's flicker respawn
    # never travels itself — but only a track that EARNED it by travelling
    # refreshes the clock. Beyond this the provenance lapses and the spot is
    # what it looks like: furniture. A person sitting longer than this is held
    # by the appearance anchor, which is the mechanism for that and does not
    # depend on this flag.
    _MOVER_PROVENANCE_MS = 7_200_000
    _GHOST_IOU = 0.5
    # Consecutive over-threshold excursions (current pos vs window median)
    # required to leave stationary/parked — see the demotion comment below.
    _DEMOTE_STREAK = 3
    # Lifetime travel (in units of the object's own bbox diagonal) beyond
    # which a track counts as a "real mover" — a subject that ARRIVED on
    # camera. Static-clutter phantoms jitter ~0.3-0.4 diag (tall/short
    # hypothesis flip); a person walking to a seat covers many diagonals.
    # The flag is sticky and inherited through the parked-ghost chain, so
    # a seated person's flicker respawns keep their presence provenance.
    _REAL_MOVER_RATIO = 1.0
    # A SECOND, lower travel latch, used only to answer the anchor's question
    # "did this subject arrive under its own power, or has it always been part
    # of the furniture?".
    #
    # `_REAL_MOVER_RATIO` cannot answer it. That one guards the phantom-spot
    # registry, where a single false mover permanently disqualifies a spot from
    # ever suppressing (568 spots are already dead that way), so it is
    # deliberately strict: a full bbox diagonal of lifetime travel. But a person
    # who walks to a chair and sits gets a track that dies in 5-7 s — measured
    # on the patio — and never banks that much travel, so the anchor refused to
    # protect exactly the subject it was written for.
    #
    # One threshold cannot serve both: a false positive costs the registry a
    # spot forever, while a false negative costs Marko his presence. Furniture
    # does not need a full body-length to be told apart from a person — the
    # static phantoms on this camera repeat at IDENTICAL coordinates for
    # minutes (centroid extent of a couple of pixels), so a third of a diagonal
    # still leaves two orders of magnitude of margin. And an anchor armed in
    # error is bounded anyway: appearance, takeover and corroboration all
    # release it. A spot killed in error is not bounded by anything.
    _ARRIVAL_RATIO = 0.35

    def __init__(
        self,
        static_move_ratio: float,
        static_move_min_px: float,
        static_window_ms: int,
        park_threshold_ms: int,
    ) -> None:
        self._static_move_ratio = static_move_ratio
        self._static_move_min_px = static_move_min_px
        self._static_window_ms = static_window_ms
        self._park_threshold_ms = park_threshold_ms
        self._tracks: dict[int, dict[str, Any]] = {}
        # track_id → (bbox, class_name, state_since_ns, last_parked_ns,
        #             mover_earned_ns)
        self._ghosts: dict[int, tuple[tuple[float, float, float, float], str, int, int, bool]] = {}

    def _forget_ghosts_at(
        self,
        bbox: tuple[float, float, float, float],
        class_name: str,
        track_id: int,
    ) -> int:
        """Drop every ghost describing this spot, not just this track's.

        A ghost describes a SPOT, and the registry exists precisely because a
        flickering static object cycles through track ids: each new id matches
        the ghost, is born parked, and writes its own entry at the same box. N
        entries per physical spot is the steady state, not an edge case.

        Popping one by track id left the rest to hold the spot parked for the
        remaining two hours of their own TTL, so the demotion — "the object
        provably moved, newborns here must not inherit parked" — did not mean
        what it said.
        """
        gone = [
            tid
            for tid, g in self._ghosts.items()
            if tid == track_id or (g[1] == class_name and bbox_iou(bbox, g[0]) >= self._GHOST_IOU)
        ]
        for tid in gone:
            del self._ghosts[tid]
        return len(gone)

    def _match_ghost(
        self,
        bbox: tuple[float, float, float, float],
        class_name: str,
        ts_ns: int,
    ) -> tuple[tuple[float, float, float, float], str, int, int, bool] | None:
        ttl_ns = self._GHOST_TTL_MS * 1_000_000
        for ghost in self._ghosts.values():
            if ghost[1] != class_name:
                continue
            if ts_ns - ghost[3] > ttl_ns:
                continue
            if bbox_iou(bbox, ghost[0]) >= self._GHOST_IOU:
                return ghost
        return None

    def matches_static_ghost(
        self,
        bbox: tuple[float, float, float, float],
        class_name: str,
        ts_ns: int,
    ) -> bool:
        """True when `bbox` sits on a parked same-class spot whose chain never
        really moved — a static-clutter phantom. Used by the activity verdict:
        phantom flickers must not hold a camera at full frame rate, but a
        flash detection on a REAL parked person's spot (real_mover ghost)
        keeps the camera at target fps so a seated person stays observed."""
        ghost = self._match_ghost(bbox, class_name, ts_ns)
        return ghost is not None and not self._ghost_mover(ghost, ts_ns)

    def _ghost_mover(self, ghost: tuple | None, ts_ns: int) -> bool:
        """Whether this spot still carries "something arrived here under its
        own power". Inheritable, but it lapses: see _MOVER_PROVENANCE_MS."""
        if ghost is None or not ghost[4]:
            return False
        return ts_ns - ghost[4] < self._MOVER_PROVENANCE_MS * 1_000_000

    def peek(self, track_id: int) -> tuple[str, int, bool, bool]:
        """This track's motion state without touching it.

        For a tick where Norfair coasted: it returned the same detection with
        a predicted box, so there is nothing new to say about whether the
        subject moved, and saying it anyway is what promoted departing
        subjects to `stationary`. An unknown track reads as active, which is
        what a track with no stillness history has always meant.
        """
        st = self._tracks.get(track_id)
        if st is None:
            return MOTION_ACTIVE, 0, False, False
        return st["state"], st["state_since_ns"], st["real_mover"], st["arrived"]

    def update(
        self,
        track_id: int,
        bbox: tuple[float, float, float, float],
        class_name: str,
        ts_ns: int,
    ) -> tuple[str, int, bool, bool]:
        x1, y1, x2, y2 = bbox
        cx = (x1 + x2) / 2.0
        cy = (y1 + y2) / 2.0
        bbox_diag = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
        st = self._tracks.get(track_id)
        if st is None:
            st = self._birth(track_id, bbox, class_name, ts_ns, cx, cy)
            return st["state"], st["state_since_ns"], st["real_mover"], st["arrived"]

        st["history"].append((ts_ns, cx, cy))
        st["last_seen_ns"] = ts_ns
        self._record_travel(st, cx, cy, bbox_diag, ts_ns)

        window_ns = self._static_window_ms * 1_000_000
        _trim_history(st, ts_ns - window_ns)
        displacement = _window_displacement(st["history"])

        # Object-relative stillness radius, floored so tiny boxes don't get a
        # sub-pixel threshold that no real detection could ever satisfy.
        thr = max(self._static_move_min_px, self._static_move_ratio * bbox_diag)
        _update_move_streak(st, cx, cy, thr)
        # "Enough history to judge stillness" = the track has existed for at
        # least the window. Deriving this from the trimmed history span instead
        # is off-by-a-frame — the trim drops the entry just outside the window,
        # so the span settles a frame short of window_ns and the promotion to
        # `stationary` almost never fires. Track age is unambiguous.
        has_full_window = (ts_ns - st["created_ns"]) >= window_ns
        # Demotion needs the same full window the promotion does: a track
        # seconds old has a median made of 2-3 points, so a hypothesis flip
        # reads as a sustained excursion and a born-parked phantom respawn
        # fired one object_unparked per flicker (observed live on .11).
        demote = has_full_window and st["move_streak"] >= self._DEMOTE_STREAK
        self._transition(
            st,
            track_id,
            bbox,
            class_name,
            ts_ns,
            still=has_full_window and displacement <= thr,
            demote=demote,
        )

        # Record BOTH stationary and parked spots: a flickering phantom
        # often dies before it survives park_threshold_ms, so waiting for
        # `parked` would never seed the ghost and every respawn would be
        # born active again (observed live: object_parked trickle at the
        # stationary promotion, ~8 s into each respawn). A ghost from a
        # real briefly-still subject is popped the moment they move (both
        # demotion branches above), so it only outlives its track when
        # the object genuinely stayed motionless through the flicker.
        if st["state"] in (MOTION_STATIONARY, MOTION_PARKED):
            self._ghosts[track_id] = (
                bbox,
                class_name,
                st["state_since_ns"],
                ts_ns,
                st["mover_earned_ns"],
            )

        return st["state"], st["state_since_ns"], st["real_mover"], st["arrived"]

    def _birth(
        self,
        track_id: int,
        bbox: tuple[float, float, float, float],
        class_name: str,
        ts_ns: int,
        cx: float,
        cy: float,
    ) -> dict[str, Any]:
        ghost = self._match_ghost(bbox, class_name, ts_ns)
        st: dict[str, Any] = {
            "history": [(ts_ns, cx, cy)],
            "state": MOTION_PARKED if ghost is not None else MOTION_ACTIVE,
            # Inherit the ghost's stillness timer so the operator-visible
            # "PARKED 25m" survives the detector flicker that recycled
            # the track id.
            "state_since_ns": ghost[2] if ghost is not None else ts_ns,
            "last_seen_ns": ts_ns,
            "created_ns": ts_ns,
            # Lifetime centroid extent — feeds the real-mover latch.
            "min_cx": cx,
            "max_cx": cx,
            "min_cy": cy,
            "max_cy": cy,
            # Provenance is inherited through the ghost chain: a seated
            # person's flicker respawn never travels itself, but its
            # ancestor did.
            "real_mover": self._ghost_mover(ghost, ts_ns),
            # Same provenance inheritance, lower bar — see _ARRIVAL_RATIO.
            "arrived": self._ghost_mover(ghost, ts_ns),
            # When a track at this spot last EARNED the flag by travelling.
            # Inherited, never refreshed by a track that did not travel —
            # that renewal is what made a phantom immortal.
            "mover_earned_ns": (ghost[4] if ghost is not None else 0),
        }
        self._tracks[track_id] = st
        if st["state"] == MOTION_PARKED:
            self._ghosts[track_id] = (
                bbox,
                class_name,
                st["state_since_ns"],
                ts_ns,
                st["mover_earned_ns"],
            )
        return st

    def _record_travel(
        self, st: dict[str, Any], cx: float, cy: float, bbox_diag: float, ts_ns: int
    ) -> None:
        if cx < st["min_cx"]:
            st["min_cx"] = cx
        elif cx > st["max_cx"]:
            st["max_cx"] = cx
        if cy < st["min_cy"]:
            st["min_cy"] = cy
        elif cy > st["max_cy"]:
            st["max_cy"] = cy
        # Evaluated on every sample, not only while a flag is unset. A track
        # that INHERITED the flags would otherwise never look at its own
        # travel, so a subject that respawned and then genuinely walked could
        # not refresh the provenance clock — it would lapse on its ancestor's
        # timestamp while the subject was still moving.
        dx = st["max_cx"] - st["min_cx"]
        dy = st["max_cy"] - st["min_cy"]
        travel = (dx * dx + dy * dy) ** 0.5
        if travel >= self._REAL_MOVER_RATIO * bbox_diag:
            st["real_mover"] = True
            # Earned, not inherited — this is the only thing that restarts the
            # clock, and it is why a phantom cannot renew a stranger's
            # provenance by being born on their spot.
            st["mover_earned_ns"] = ts_ns
        if travel >= self._ARRIVAL_RATIO * bbox_diag:
            st["arrived"] = True

    def _transition(
        self,
        st: dict[str, Any],
        track_id: int,
        bbox: tuple[float, float, float, float],
        class_name: str,
        ts_ns: int,
        *,
        still: bool,
        demote: bool,
    ) -> None:
        prev_state = st["state"]
        if prev_state == MOTION_ACTIVE:
            if still:
                st["state"] = MOTION_STATIONARY
                st["state_since_ns"] = ts_ns
        elif prev_state == MOTION_STATIONARY:
            if demote:
                st["state"] = MOTION_ACTIVE
                st["state_since_ns"] = ts_ns
                self._forget_ghosts_at(bbox, class_name, track_id)
            elif ts_ns - st["state_since_ns"] >= self._park_threshold_ms * 1_000_000:
                st["state"] = MOTION_PARKED
                # Deliberately NOT resetting state_since_ns: the object has
                # been still since the stationary promotion, and "PARKED 5m"
                # should mean five minutes of stillness — not five minutes
                # since a bookkeeping transition (operator-reported: the
                # visible timer jumping back to 0 on the promotion reads as
                # a tracking glitch).
        elif prev_state == MOTION_PARKED and demote:
            st["state"] = MOTION_ACTIVE
            st["state_since_ns"] = ts_ns
            # The object provably moved — this spot is no longer a static-
            # object location, so newborns there must not inherit parked.
            self._forget_ghosts_at(bbox, class_name, track_id)

    def inherit_arrival(self, track_id: int) -> None:
        """A track that CONTINUES a known subject (anchor handover) is an
        arrival by provenance — its predecessor walked in, and the hold just
        proved they are the same person. Without this the successor starts
        earning travel from zero, and if it dies within a few seconds (live:
        patio 155→166 died before banking 0.35 diagonals) it is never
        anchor-eligible, so the NEXT break drops the baton. `real_mover` is
        deliberately NOT inherited — the phantom registry keeps its full-
        diagonal proof."""
        st = self._tracks.get(track_id)
        if st is not None:
            st["arrived"] = True

    def set_params(
        self,
        static_move_ratio: float,
        park_threshold_ms: int,
        static_window_ms: int,
        static_move_min_px: float,
    ) -> None:
        """Apply per-camera tuning (Settings → Cameras → Mirovanje) to a LIVE
        state machine — track histories and states survive the change, so the
        operator can widen the stillness radius on an occlusion-split scene
        and watch the flapping stop without resetting parked timers.

        All four, not two. `static_window_ms` and `static_move_min_px` are
        editable in the same panel and were read once, at construction; a
        MotionTracker is rebuilt only when its camera is evicted, which never
        happens on an always-on camera. So the api reported the new value, the
        UI rendered it as in force, and the running state machine kept the one
        it was born with for the life of the container — the exact failure the
        settings module says it exists to prevent."""
        self._static_move_ratio = static_move_ratio
        self._park_threshold_ms = park_threshold_ms
        self._static_window_ms = static_window_ms
        self._static_move_min_px = static_move_min_px

    def gc(self, ts_ns: int) -> None:
        cutoff = ts_ns - self._GC_GRACE_MS * 1_000_000
        stale = [tid for tid, st in self._tracks.items() if st["last_seen_ns"] < cutoff]
        for tid in stale:
            del self._tracks[tid]
        # Ghosts outlive their track by design (that's the whole point) but
        # expire once nothing has parked on the spot for the TTL.
        ghost_cutoff = ts_ns - self._GHOST_TTL_MS * 1_000_000
        expired = [tid for tid, g in self._ghosts.items() if g[3] < ghost_cutoff]
        for tid in expired:
            del self._ghosts[tid]
