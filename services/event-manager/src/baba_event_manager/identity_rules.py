"""Shared evidence for live, finalized and late face matches."""

from __future__ import annotations

from typing import Any

from baba_core.face import FACE_ID_MIN_PX

# $1..$3 are always supplied by face_args. Each vector must qualify on its own:
# a large face on one frame cannot vouch for a tiny one in another frame.
ELIGIBLE_FACE = """
    s.face_embedding IS NOT NULL AND s.face_embedding_model = $1::text
    AND (s.face_score IS NULL OR s.face_score >= $2::float8)
    AND s.face_px >= $3::float8 AND s.face_realigned IS NOT FALSE
"""
ENROLLED_FACES = """
    SELECT l.global_id, l.name, r.face_embedding
      FROM identity_reference_photos r JOIN identity_labels l USING (global_id)
     WHERE r.face_embedding IS NOT NULL AND r.face_embedding_model = $1::text
       AND (r.face_px IS NULL OR r.face_px >= $3::float8)
       AND COALESCE(l.match_kind, l.kind) = 'person' AND l.name IS NOT NULL
    UNION ALL
    SELECT global_id, name, face_embedding FROM identity_labels
     WHERE face_embedding IS NOT NULL AND face_embedding_model = $1::text
       AND COALESCE(match_kind, kind) = 'person' AND name IS NOT NULL
"""


def face_args(config) -> tuple[str, float, float]:
    return config.face_embedding_model, config.reid_face_sample_min_score, FACE_ID_MIN_PX


async def enrolled_match(
    conn, config, *, track_id=None, camera_id=None, local_ids=None, since=None
):
    rows = await conn.fetch(
        f"""
        WITH named_face AS ({ENROLLED_FACES}), faces AS (
            SELECT s.face_embedding FROM track_embedding_samples s
             WHERE {ELIGIBLE_FACE}
               AND (s.track_id = $4::uuid OR (
                    $4::uuid IS NULL AND s.track_id IS NULL
                    AND s.camera_id = $5::uuid AND s.local_track_id = ANY($6::int[])
                    AND s.captured_at >= $7::timestamptz))
        )
        SELECT nf.global_id, nf.name, min(nf.face_embedding <=> f.face_embedding) AS dist
          FROM named_face nf CROSS JOIN faces f
         GROUP BY nf.global_id, nf.name
         ORDER BY dist LIMIT 2
        """,  # noqa: S608
        *face_args(config),
        track_id,
        camera_id,
        local_ids,
        since,
    )
    if not rows or rows[0]["dist"] >= config.reid_face_cosine_threshold:
        return None
    hit, _ = face_match_survives_rivals(rows)
    return hit


# How far the winning identity must beat the nearest OTHER identity before a
# face match means anything. A distance under the threshold says this face
# resembles a face we have seen; it does not say it resembles THAT person more
# than anyone else, which is the question an identity answers.
#
# Measured over 604 face samples on tracks matched by face in the seven days to
# 31.08: the average gap to the next identity is 0.304, so an honest match is
# nowhere near this line. But 21% of accepted matches sat under 0.05, and 12%
# had another identity strictly CLOSER than the one they were given. The
# distribution has its knee there — widening to 0.10 adds six points and 0.15
# only nine — so under 0.05 is the undecidable cloud and above it the population
# is genuinely separated.
#
# Ana drove away at 09:12 on 31.08 and a patio face at 09:56 was given her
# name at 0.669, out of a neighbourhood of 0.663, 0.669, 0.709 and 0.723. It won
# by 0.006. Her own enrolled photographs are 0.994 from that face.
FACE_RIVAL_MARGIN = 0.05


def face_match_survives_rivals(
    rows: list, margin: float = FACE_RIVAL_MARGIN
) -> tuple[Any, float | None]:
    """The chosen candidate, unless a different identity is just as close.

    Returns (chosen, gap to the nearest rival identity). `chosen` is None when
    the neighbourhood cannot tell two identities apart.
    """
    if not rows:
        return None, None
    chosen = rows[0]
    gid = chosen["global_id"]
    rivals = [
        float(r["dist"])
        for r in rows[1:]
        if r["global_id"] is not None
        and gid is not None
        and r["global_id"] != gid
        and r["dist"] is not None
    ]
    if not rivals or chosen["dist"] is None:
        return chosen, None
    gap = min(rivals) - float(chosen["dist"])
    return (chosen if gap >= margin else None), gap


def survives_rivals(
    best_gid: Any,
    best_dist: float | None,
    runner_up_dist: float | None,
    margin: float = FACE_RIVAL_MARGIN,
) -> bool:
    """The same rule where the candidates arrive as two numbers rather than
    rows — the shape the live matcher and the resweep have.

    A runner-up that does not exist is not a rival: one enrolled identity
    cannot be confused with a second one that is not there.
    """
    if best_gid is None or best_dist is None:
        return False
    if runner_up_dist is None:
        return True
    return runner_up_dist - best_dist >= margin
