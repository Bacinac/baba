"""Motion transitions of a track: coming to rest and leaving the spot it rested in."""

from __future__ import annotations

from baba_core import VEHICLE_GROUP
from baba_core.events import TrackEvent
from baba_core.wire import TracksMessage, TrackWire

from baba_event_manager._state import TrackState
from baba_event_manager.observation import travel_ratio

# A track whose bbox comes within this fraction of a frame edge is treated as
# entering/leaving rather than parked-in-place — suppresses the misleading
# object_parked a car emits while pausing at the gate on its way out.
_EDGE_MARGIN_FRAC = 0.015


def came_to_rest(
    last_state: str, cur_state: str, at_frame_edge: bool, already_emitted: bool
) -> bool:
    """Whether this observation is the moment the object stopped.

    A box on a frame edge is entering or leaving, so the edge suppresses the
    report — but only while the tracker still says `stationary`. Reaching
    `parked` takes sustained stillness, which a car on its way out never
    spends, and without that deferral a car parked with its bumper in the last
    few pixels of frame never files a visit at all.
    """
    if cur_state == "parked" and not already_emitted:
        return True
    return last_state == "active" and cur_state in ("stationary", "parked") and not at_frame_edge


def left_rest(
    rest: tuple[float, float, float, float] | None,
    bbox: tuple[float, float, float, float],
    ratio: float,
) -> bool:
    """Whether a box has moved off the one it rested in by `ratio` of its size."""
    if rest is None:
        return True
    dx = (bbox[0] + bbox[2]) / 2.0 - (rest[0] + rest[2]) / 2.0
    dy = (bbox[1] + bbox[3]) / 2.0 - (rest[1] + rest[3]) / 2.0
    diag = ((rest[2] - rest[0]) ** 2 + (rest[3] - rest[1]) ** 2) ** 0.5
    return (dx * dx + dy * dy) ** 0.5 >= ratio * max(1.0, diag)


def note_motion(
    msg: TracksMessage,
    t: TrackWire,
    rec: TrackState,
    pending: list[TrackEvent],
    static_move_ratio: float,
) -> None:
    """Motion-state transition events.

    A single object_parked when the tracker promotes from active to either
    stationary or parked, and a single object_unparked on the inverse
    transition. The operator gets a one-line-per-arrival/departure timeline
    instead of the per-frame zone_enter spam that would otherwise come from
    a parked car (the tracker's centroid jitter eventually trips the zone
    boundary on long-stay cars in any non-trivial zone).
    """
    # A hold wire is the appearance anchor repeating a spot, not a
    # detection, and it always says `parked`. The anchor arms on anyone who
    # walked in, so a person leaving through the door left a hold on their
    # exit box for the ten seconds it takes to read the spot as empty, and
    # each one filed an object_parked on an empty terrace: 136 of the
    # patio's 503 in a week.
    if t.held:
        return
    cur_motion = t.motion_state or "active"
    if cur_motion == "active" or t.ever_moved:
        rec.ever_active = True
    # A track whose bbox touches a frame edge is entering or LEAVING, not
    # parking in place — a car that pauses at the gate on its way out
    # (bbox at the frame edge, shrinking) would otherwise be labelled
    # object_parked right before the track is lost (live: West red car
    # "parked" at [38,…] as it exited the Side Gate). Unpark is NOT gated —
    # a real departure must fire.
    fw, fh = float(msg.frame_width), float(msg.frame_height)
    at_frame_edge = (
        fw > 0
        and fh > 0
        and (
            t.x1 <= fw * _EDGE_MARGIN_FRAC
            or t.x2 >= fw * (1.0 - _EDGE_MARGIN_FRAC)
            or t.y2 >= fh * (1.0 - _EDGE_MARGIN_FRAC)
        )
    )
    # Only something that moved can come to rest. The edge deferral in
    # came_to_rest reports any parked state not yet reported, and a track
    # BORN parked (a static-clutter phantom, an IR re-birth) is one: without
    # this gate each such birth filed an object_parked — 1.1k a week became
    # 33k from 17.08.2026.
    #
    # And it has to be THIS record that moved, by the measure that calls a
    # finished track static. Every newborn is `active` for its first
    # seconds and a respawn inherits `ever_moved` from the car that drove
    # in hours ago, so `ever_active` alone let each re-detection of a
    # standing car file an arrival: 311 vehicle object_parked in a week
    # against 9 real arrivals, 121 of them one neighbour's car behind the
    # gate camera's fence whose box flips between two shapes.
    rest = (
        rec.ever_active
        and travel_ratio(rec) >= static_move_ratio
        and came_to_rest(rec.last_motion_state, cur_motion, at_frame_edge, rec.parked_emitted)
    )
    bbox = (t.x1, t.y1, t.x2, t.y2)
    if cur_motion in ("stationary", "parked"):
        rec.came_to_rest = True
        rec.rest_bbox = bbox
        if rec.unpark_pending:
            # Back at rest without having left the spot: a box that
            # flipped, not a departure and not a second arrival.
            rec.unpark_pending = False
            rec.last_motion_state = cur_motion
            return
    elif rec.unpark_pending:
        if left_rest(rec.rest_bbox, bbox, static_move_ratio):
            rec.unpark_pending = False
            rec.parked_emitted = False
            pending.append(
                TrackEvent(
                    "object_unparked",
                    t.track_id,
                    rec.db_track_id,
                    t.class_id,
                    t.class_name,
                    bbox,
                )
            )
        return
    if cur_motion == rec.last_motion_state and not rest:
        return
    if rest:
        rec.parked_emitted = True
        pending.append(
            TrackEvent("object_parked", t.track_id, rec.db_track_id, t.class_id, t.class_name, bbox)
        )
        # A vehicle that has come to rest has finished its arrival, so
        # close the visit here rather than holding the row open for the
        # hours it stands there. That delay was not cosmetic: `tracks` is
        # written only at finalize, so a parked car existed nowhere the
        # rest of the system could see it, and the plate sweep — which
        # reads finished tracks — could not read its plate until it left.
        # Measured 2026-07-29: an arrival at 16:41 whose plate was legible
        # for 26 consecutive frames was still unread hours later.
        #
        # ever_active is what separates an arrival from a re-detection:
        # under IR a standing car is repeatedly lost and re-born, and those
        # respawns never moved. One night produced twenty of them; without
        # this gate each would now file its own "arrival".
        if rec.ever_active and t.class_id in VEHICLE_GROUP:
            rec.park_finalize_due = True
    elif rec.last_motion_state in ("stationary", "parked") and cur_motion == "active":
        # Reported once the subject is out of the box it rested in, by the
        # measure that let it park. The state alone flips with the box: one
        # neighbour's car behind a fence filed 51 departures in a week, and
        # the departure tile opens on the camera's last one.
        if left_rest(rec.rest_bbox, bbox, static_move_ratio):
            rec.parked_emitted = False
            pending.append(
                TrackEvent(
                    "object_unparked",
                    t.track_id,
                    rec.db_track_id,
                    t.class_id,
                    t.class_name,
                    bbox,
                )
            )
        else:
            rec.unpark_pending = True
    rec.last_motion_state = cur_motion
