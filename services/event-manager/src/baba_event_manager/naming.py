"""Names come from enrolled faces or pet references. Appearance can group anonymous visits."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from uuid import UUID

from baba_core import PERSON_CLASS_ID, PET_GROUP, group_for

from baba_event_manager.config import EventManagerConfig
from baba_event_manager.identity_rules import (
    ELIGIBLE_FACE,
    enrolled_match,
    face_args,
    face_match_survives_rivals,
)

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Naming:
    global_id: UUID
    # 'match' | 'new'
    decision: str
    # The face match that named the track: a curated reference or an anonymous
    # past track's cluster.
    face: dict | None = None
    # The same-day anonymous cluster the track joined by body.
    body_cluster: dict | None = None

    @property
    def source(self) -> str:
        if self.decision == "match" and self.face is not None:
            return "face"
        return "body"

    @property
    def dist(self) -> float | None:
        if self.face is not None:
            return float(self.face["dist"]) if self.face["dist"] is not None else None
        if self.body_cluster is not None:
            return float(self.body_cluster["dist"])
        return None


def reference_kind_for_class(class_id: int, config: EventManagerConfig) -> tuple[str | None, float]:
    """Map a track's majority class to its non-person identity `kind` and the
    body-reference distance threshold. Persons return (None, 0.0) — they never
    body-reference-match; identity is face-only. So do VEHICLES: measured on
    this property, a stranger's dark car sits closer to the enrolled reference
    than the owner's own car (0.128 against 0.170), so appearance naming a
    vehicle is a machine for stamping the household name on visitors — the
    plate names a vehicle, or nothing does. dog/cat both map to 'pet' (the
    detector flips between them, so the pool is intentional — nearest
    reference decides which pet)."""
    if class_id in PET_GROUP:
        return "pet", config.reid_body_reference_pet_threshold
    return None, 0.0


async def name_track(
    conn,
    config: EventManagerConfig,
    cam_slug: str,
    cam_id: UUID,
    local_tid: int,
    class_id: int,
    track_id: UUID,
    has_samples: bool,
) -> Naming:
    if has_samples and class_id == PERSON_CLASS_ID:
        named = await enrolled_match(conn, config, track_id=track_id)
        if named is not None:
            return Naming(named["global_id"], "match", face=dict(named, source="reference"))
        face = await _face_match(conn, config, cam_slug, local_tid, track_id)
        if face is not None:
            return Naming(face["global_id"] or face["id"], "match", face=face)
    return await _by_appearance(conn, config, cam_id, class_id, track_id, has_samples)


async def _face_match(
    conn, config: EventManagerConfig, cam_slug: str, local_tid: int, track_id: UUID
) -> dict | None:
    """Anonymous grouping cannot compete with or supply a person's name."""
    face_rows = await conn.fetch(
        f"""
        WITH samples AS (
            SELECT s.face_embedding FROM track_embedding_samples s
             WHERE s.track_id = $4::uuid AND {ELIGIBLE_FACE}
               AND ($5::float8 <= 0 OR s.face_score >= $5::float8)
        )
        SELECT t.id, t.global_id, 'track'::text AS source,
               min(t.face_embedding <=> ne.face_embedding) AS dist
          FROM tracks t CROSS JOIN samples ne
         WHERE t.id <> $4 AND t.class_id = 0
           AND t.face_embedding IS NOT NULL AND t.face_embedding_model = $1
           AND t.face_px >= $3 AND t.ended_at > now() - make_interval(days => $6::int)
           AND NOT EXISTS (
               SELECT 1 FROM identity_labels il WHERE il.global_id = COALESCE(t.global_id, t.id)
           )
         GROUP BY t.id, t.global_id ORDER BY dist LIMIT 16
        """,  # noqa: S608
        *face_args(config),
        track_id,
        config.reid_confident_face_score,
        config.reid_window_days,
    )
    hit, rival_gap = face_match_survives_rivals(list(face_rows or []))
    if hit is None:
        if face_rows:
            log.info(
                "face re-ID declined on cam=%s track=%s: nearest %.3f and the next "
                "identity only %.3f further — the neighbourhood cannot tell them apart",
                cam_slug,
                local_tid,
                float(face_rows[0]["dist"]),
                rival_gap if rival_gap is not None else -1.0,
            )
        return None
    if hit["dist"] is None or hit["dist"] >= config.reid_face_cosine_threshold:
        return None
    return dict(hit, modality="face")


async def _by_appearance(
    conn,
    config: EventManagerConfig,
    cam_id: UUID,
    class_id: int,
    track_id: UUID,
    has_samples: bool,
) -> Naming:
    # An operator-enrolled PET reference is the only appearance path that names
    # a non-person. Match MIN over that identity's reference photos and adopt
    # the nearest only when it is under the threshold AND clearly closer than
    # the runner-up (the margin keeps a cat off a dog's card). Runs before
    # anonymous clustering so a known pet becomes ITSELF, not a fresh card.
    ref_kind, ref_thresh = reference_kind_for_class(class_id, config)
    if has_samples and ref_kind is not None and ref_thresh > 0:
        ref_rows = await conn.fetch(
            """
            WITH me AS (SELECT embedding FROM tracks WHERE id = $1)
            SELECT il.global_id,
                   MIN(rp.body_embedding <=> (SELECT embedding FROM me)) AS dist
            FROM identity_reference_photos rp
            JOIN identity_labels il
              ON il.global_id = rp.global_id
             AND COALESCE(il.match_kind, il.kind) = $2
            WHERE rp.body_embedding IS NOT NULL
            GROUP BY il.global_id
            ORDER BY dist ASC
            LIMIT 2
            """,
            track_id,
            ref_kind,
        )
        if ref_rows and ref_rows[0]["dist"] is not None and ref_rows[0]["dist"] < ref_thresh:
            best_d = ref_rows[0]["dist"]
            runner_d = ref_rows[1]["dist"] if len(ref_rows) > 1 else None
            if runner_d is None or (runner_d - best_d) >= config.reid_body_reference_margin:
                return Naming(ref_rows[0]["global_id"], "match")

    # Fold into an existing ANONYMOUS cluster by BODY appearance — but only
    # inside the envelope where appearance == identity: same camera, same day
    # (reid_body_cluster_window_hours), tight OSNet distance, and the candidate
    # must NOT be named/enrolled (those stay face-only). This consolidates
    # repeat visits of one unnamed subject into a single card without ever
    # risking the body→named over-merge vortex.
    if (
        has_samples
        and config.reid_body_cluster_window_hours > 0
        and config.reid_body_cluster_threshold > 0
    ):
        cluster = await conn.fetchrow(
            """
            WITH me AS (SELECT embedding FROM tracks WHERE id = $1)
            SELECT t.global_id,
                   (t.embedding <=> (SELECT embedding FROM me)) AS dist
            FROM tracks t
            WHERE t.id <> $1
              AND t.embedding IS NOT NULL
              AND t.camera_id = $2
              AND t.class_id = ANY($3::int[])
              AND t.ended_at > now() - make_interval(hours => $4)
              AND NOT EXISTS (
                  SELECT 1 FROM identity_labels il
                  WHERE il.global_id = t.global_id)
              AND NOT EXISTS (
                  SELECT 1 FROM identity_reference_photos rp
                  WHERE rp.global_id = t.global_id)
            ORDER BY dist ASC
            LIMIT 1
            """,
            track_id,
            cam_id,
            [int(c) for c in group_for(class_id)],
            config.reid_body_cluster_window_hours,
        )
        if (
            cluster is not None
            and cluster["dist"] is not None
            and cluster["dist"] < config.reid_body_cluster_threshold
        ):
            return Naming(cluster["global_id"], "match", body_cluster=cluster)

    # A fresh anonymous identity seeded from the track's own id, so global_id
    # is always set. The operator names anonymous clusters in the UI.
    return Naming(track_id, "new")
