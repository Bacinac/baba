"""A camera that looks somewhere else reports nothing wrong.

South, 4.12.2026 20:15: the camera rebooted, ran its pan/tilt self-test and
came to rest facing a bush. For six days the picture was sharp (no
`lens_obstructed`), frames flowed (no `camera_offline`) and every zone lay over
the wrong ground.

The view is compared with what this camera has looked at before. Brightness
says nothing, so the signature is where the edges are: the gradient field of a
small, contrast-normalised luma picture, cut into a grid. Each cell
is judged alone: a parked van or a leaf on the lens takes some cells and leaves
the rest agreeing, while a turned camera leaves none. A cell without texture in
either picture (sky, fog, a night without IR) has no vote, so a blind picture
is never called a moved one.

Measured on the recordings of 4.-11.12.2026, one frame every 20-30 min,
counting the cells of twelve that agree with the best reference: west (a lamp
glaring over half the night picture) never below 6 in 240 frames once its
first day was learned, patio never below 8 in 323, shed never below 7 in 322.
South across its turn: 8-12 before, 0 of 10 after, every frame to 11.12.
Backyard followed someone away on 7.12. from 13:20 to 15:20: 0 of 12 throughout.

A direct comparison across lights does not hold: west by day against west by
night agrees in 1-3 cells, no better than two different cameras (a plain
gradient even reads IR as the opposite edge, hence the doubled angle below).
So the lights are learned, not bridged, and the question becomes which looks
may be learned. For a day from its first reference a camera learns every look
that holds for ten minutes; after that the bank is closed to anything that
does not agree with it, and such a view is the camera having moved. A move
inside that first day goes unseen, which is the price of not being told which
picture is the right one.

The bank is kept in Postgres (`camera_view_refs`); without it a restart after
a move would learn the bush as home and announce the camera's return.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import asyncpg
import cv2
import numpy as np
from baba_core.frame_ring import PIXEL_FORMAT_NV12, RingFrame

log = logging.getLogger(__name__)

GRID_W, GRID_H = 96, 54
CELLS_X, CELLS_Y = 4, 3
_CELL_LEN = 2 * (GRID_W // CELLS_X) * (GRID_H // CELLS_Y)
# Luma spread (grey levels) below which contrast is not stretched further: a
# covered or fogged picture must come out flat, not as amplified noise.
_CONTRAST_FLOOR = 6.0

CHECK_EVERY_NS = 10_000_000_000
# A cell votes when its gradient energy is at least this in BOTH pictures.
CELL_TEXTURE = 6.0
# Two cells show the same ground when their gradient fields correlate this well.
CELL_AGREES = 0.5
# This many agreeing cells is the same view, whatever the light.
SAME_VIEW_CELLS = 4
# A moved view: enough cells to judge by, and at most this many agreeing with
# any reference.
MOVED_MIN_CELLS = 6
MOVED_MAX_AGREE = 1
# How long the view must stay away before it is called moved, and back before
# it is called returned.
MOVED_AFTER_NS = 600_000_000_000
RETURNED_AFTER_NS = 30_000_000_000
# The same view, yet this unlike its best reference for this long: a new light.
LEARN_BELOW = 0.8
LEARN_AFTER_NS = 60_000_000_000
# From its first reference a camera is given a day and a night to show every
# light it lives under: a look that holds for MOVED_AFTER_NS is learned instead
# of reported. After that the bank only grows from views that agree with it.
LEARNING_NS = 86_400_000_000_000
MAX_REFERENCES = 16


def luma(frame: RingFrame) -> np.ndarray:
    if frame.pixel_format == PIXEL_FORMAT_NV12:
        return frame.pixels[: frame.height, : frame.width]
    return cv2.cvtColor(frame.pixels, cv2.COLOR_RGB2GRAY)


def signature(y: np.ndarray) -> np.ndarray:
    """(cells, values) float32: each grid cell's gradient field."""
    g = cv2.resize(y, (GRID_W, GRID_H), interpolation=cv2.INTER_AREA).astype(np.float32)
    g = cv2.GaussianBlur(g, (0, 0), 1.0)
    g = (g - g.mean()) / max(float(g.std()), _CONTRAST_FLOOR)
    gx, gy = cv2.Sobel(g, cv2.CV_32F, 1, 0), cv2.Sobel(g, cv2.CV_32F, 0, 1)
    # Doubled angle: an edge keeps its direction when IR turns dark-on-light
    # into light-on-dark, which the plain gradient reads as the opposite edge.
    m = np.sqrt(gx * gx + gy * gy) + 1e-6
    f = np.stack([(gx * gx - gy * gy) / m, 2 * gx * gy / m])
    ch, cw = GRID_H // CELLS_Y, GRID_W // CELLS_X
    return (
        f.reshape(2, CELLS_Y, ch, CELLS_X, cw)
        .transpose(1, 3, 0, 2, 4)
        .reshape(CELLS_Y * CELLS_X, _CELL_LEN)
    )


@dataclass
class Reference:
    learned_ns: int
    matched_ns: int
    cells: np.ndarray
    norms: np.ndarray = field(init=False)

    def __post_init__(self) -> None:
        self.norms = np.linalg.norm(self.cells, axis=1)


def compare(cells: np.ndarray, norms: np.ndarray, ref: Reference) -> tuple[int, int, float]:
    """(agreeing cells, cells with a vote, whole-picture correlation)."""
    dots = (cells * ref.cells).sum(axis=1)
    vote = (norms >= CELL_TEXTURE) & (ref.norms >= CELL_TEXTURE)
    cos = dots[vote] / (norms[vote] * ref.norms[vote])
    whole = float(dots.sum() / (np.linalg.norm(norms) * np.linalg.norm(ref.norms) + 1e-9))
    return int((cos >= CELL_AGREES).sum()), int(vote.sum()), whole


@dataclass
class Learned:
    """What one observation changed in the bank, for the store."""

    added: Reference | None = None
    dropped: list[int] = field(default_factory=list)


@dataclass
class _Run:
    since_ns: int = 0
    last_ns: int = 0
    n: int = 0

    def add(self, ts_ns: int) -> int:
        if self.n == 0:
            self.since_ns = ts_ns
        self.last_ns = ts_ns
        self.n += 1
        return ts_ns - self.since_ns

    def clear(self) -> None:
        self.n = 0


@dataclass
class _Camera:
    refs: list[Reference] = field(default_factory=list)
    loaded: bool = False
    checked_ns: int = 0
    # None: no verdict yet. 0: looking where it should. >0: moved since then.
    moved_ns: int | None = None
    away: _Run = field(default_factory=_Run)
    back: _Run = field(default_factory=_Run)
    novel: _Run = field(default_factory=_Run)
    # Learning day: the look being watched until it has held long enough.
    settling: Reference | None = None


class CameraViews:
    def __init__(self) -> None:
        self._cams: dict[str, _Camera] = {}

    def loaded(self, slug: str) -> bool:
        cam = self._cams.get(slug)
        return cam is not None and cam.loaded

    def load(self, slug: str, refs: list[Reference]) -> None:
        cam = self._cams.setdefault(slug, _Camera())
        cam.refs = refs[-MAX_REFERENCES:]
        cam.loaded = True

    def forget_camera(self, slug: str) -> None:
        self._cams.pop(slug, None)

    def due(self, slug: str, ts_ns: int) -> bool:
        cam = self._cams.get(slug)
        return cam is not None and cam.loaded and ts_ns - cam.checked_ns >= CHECK_EVERY_NS

    def verdict(self, slug: str) -> int | None:
        cam = self._cams.get(slug)
        return cam.moved_ns if cam is not None else None

    def matched(self, slug: str) -> dict[int, int]:
        cam = self._cams.get(slug)
        return {r.learned_ns: r.matched_ns for r in cam.refs} if cam else {}

    def slugs(self) -> list[str]:
        return [s for s, c in self._cams.items() if c.loaded]

    def stand_down(self, slug: str) -> None:
        """The camera was turned on purpose: nothing to judge, nothing to learn,
        and no verdict until it is back and looked at again."""
        cam = self._cams.get(slug)
        if cam is None:
            return
        cam.moved_ns = None
        cam.away.clear()
        cam.back.clear()
        cam.novel.clear()
        cam.settling = None

    def new_home(self, slug: str, since_ns: int) -> list[int]:
        """The operator declared a new home position: references learned
        before it describe the old one. Returns their keys."""
        cam = self._cams.get(slug)
        if cam is None:
            return []
        old = [r.learned_ns for r in cam.refs if r.learned_ns < since_ns]
        if old:
            cam.refs = [r for r in cam.refs if r.learned_ns >= since_ns]
            self.stand_down(slug)
            log.warning("view: camera=%s has a new home, %d references dropped", slug, len(old))
        return old

    def observe(self, slug: str, y: np.ndarray, ts_ns: int) -> Learned:
        cam = self._cams[slug]
        cam.checked_ns = ts_ns
        cells = signature(y)
        norms = np.linalg.norm(cells, axis=1)
        textured = int((norms >= CELL_TEXTURE).sum())
        if not cam.refs:
            if textured < MOVED_MIN_CELLS:
                return Learned()
            log.info("view: camera=%s first reference learned", slug)
            cam.moved_ns = 0
            return self._learn(cam, cells, ts_ns)
        scored = [(compare(cells, norms, r), r) for r in cam.refs]
        (agree, _votes, whole), best = max(scored, key=lambda s: (s[0][0], s[0][2]))
        if agree >= SAME_VIEW_CELLS:
            best.matched_ns = ts_ns
            cam.away.clear()
            cam.settling = None
            if cam.moved_ns:
                if cam.back.add(ts_ns) >= RETURNED_AFTER_NS:
                    log.warning("view: camera=%s is back where it looked", slug)
                    cam.moved_ns = 0
            else:
                cam.moved_ns = 0
            if whole >= LEARN_BELOW:
                cam.novel.clear()
            elif cam.novel.add(ts_ns) >= LEARN_AFTER_NS:
                cam.novel.clear()
                log.info(
                    "view: camera=%s same view under a new light (agree=%d whole=%.2f), learned",
                    slug,
                    agree,
                    whole,
                )
                return self._learn(cam, cells, ts_ns)
            return Learned()
        cam.back.clear()
        cam.novel.clear()
        if ts_ns - cam.refs[0].learned_ns < LEARNING_NS:
            held = cam.settling
            if (
                held is None
                or textured < MOVED_MIN_CELLS
                or compare(cells, norms, held)[0] < SAME_VIEW_CELLS
            ):
                cam.settling = (
                    Reference(ts_ns, ts_ns, cells) if textured >= MOVED_MIN_CELLS else None
                )
            elif ts_ns - held.learned_ns >= MOVED_AFTER_NS:
                cam.settling = None
                log.info("view: camera=%s learning day, a look that held is learned", slug)
                return self._learn(cam, cells, ts_ns)
            return Learned()
        elsewhere = (
            textured >= MOVED_MIN_CELLS
            and agree <= MOVED_MAX_AGREE
            and all(s[1] >= MOVED_MIN_CELLS for s, _ in scored)
        )
        if elsewhere and cam.away.add(ts_ns) >= MOVED_AFTER_NS and not cam.moved_ns:
            cam.moved_ns = cam.away.since_ns
            log.warning(
                "view: camera=%s moved — %d of %d cells agree with its best reference for %d s",
                slug,
                agree,
                textured,
                (ts_ns - cam.away.since_ns) // 1_000_000_000,
            )
        return Learned()

    def _learn(self, cam: _Camera, cells: np.ndarray, ts_ns: int) -> Learned:
        # The moment is the reference's key in Postgres, which keeps microseconds.
        ts_ns -= ts_ns % 1000
        ref = Reference(ts_ns, ts_ns, cells.astype(np.float16).astype(np.float32))
        out = Learned(added=ref)
        cam.refs.append(ref)
        while len(cam.refs) > MAX_REFERENCES:
            # The first reference dates the learning day and stays.
            oldest = min(cam.refs[1:], key=lambda r: r.matched_ns)
            cam.refs.remove(oldest)
            out.dropped.append(oldest.learned_ns)
        return out


class ViewStore:
    """The reference bank in Postgres, keyed by the camera's slug."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None

    async def start(self) -> None:
        self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=2)
        await self._pool.fetchval("SELECT count(*) FROM camera_view_refs")

    async def stop(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def load(self, slug: str) -> list[Reference]:
        assert self._pool is not None
        rows = await self._pool.fetch(
            """
            SELECT (extract(epoch FROM r.learned_at) * 1000000)::bigint * 1000 AS learned_ns,
                   (extract(epoch FROM r.matched_at) * 1000000)::bigint * 1000 AS matched_ns,
                   r.signature
              FROM camera_view_refs r JOIN cameras c ON c.id = r.camera_id
             WHERE c.slug = $1
             ORDER BY r.learned_at
            """,
            slug,
        )
        refs = []
        for r in rows:
            cells = np.frombuffer(r["signature"], dtype=np.float16)
            # A signature of another grid is of no use to this one.
            if cells.size == CELLS_X * CELLS_Y * _CELL_LEN:
                refs.append(
                    Reference(
                        r["learned_ns"],
                        r["matched_ns"],
                        cells.astype(np.float32).reshape(CELLS_X * CELLS_Y, _CELL_LEN),
                    )
                )
        return refs

    async def apply(self, slug: str, change: Learned) -> None:
        assert self._pool is not None
        if change.added is not None:
            await self._pool.execute(
                """
                INSERT INTO camera_view_refs (camera_id, learned_at, matched_at, signature)
                SELECT c.id, t.at, t.at, $3::bytea
                  FROM cameras c,
                       (SELECT to_timestamp(0) + ($2::bigint / 1000) * interval '1 microsecond' AS at) t
                 WHERE c.slug = $1
                ON CONFLICT DO NOTHING
                """,
                slug,
                change.added.learned_ns,
                change.added.cells.astype(np.float16).tobytes(),
            )
        await self.drop(slug, change.dropped)

    async def drop(self, slug: str, learned_ns: list[int]) -> None:
        assert self._pool is not None
        if learned_ns:
            await self._pool.execute(
                """
                DELETE FROM camera_view_refs r USING cameras c
                 WHERE c.id = r.camera_id AND c.slug = $1
                   AND (extract(epoch FROM r.learned_at) * 1000000)::bigint * 1000 = ANY($2::bigint[])
                """,
                slug,
                learned_ns,
            )

    async def touch(self, slug: str, matched: dict[int, int]) -> None:
        assert self._pool is not None
        if matched:
            await self._pool.execute(
                """
                UPDATE camera_view_refs r
                   SET matched_at = m.matched_at
                  FROM cameras c,
                       (SELECT u.learned_ns,
                               to_timestamp(0) + (u.matched_ns / 1000) * interval '1 microsecond'
                                   AS matched_at
                          FROM unnest($2::bigint[], $3::bigint[]) AS u(learned_ns, matched_ns)) m
                 WHERE c.id = r.camera_id AND c.slug = $1
                   AND (extract(epoch FROM r.learned_at) * 1000000)::bigint * 1000 = m.learned_ns
                   AND r.matched_at < m.matched_at
                """,
                slug,
                list(matched),
                list(matched.values()),
            )
