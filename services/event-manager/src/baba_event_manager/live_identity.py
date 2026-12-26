"""Cache a face match only for the lifetime of the visit that produced it."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from baba_event_manager._state import TrackState
from baba_event_manager.identity_rules import enrolled_match

log = logging.getLogger(__name__)

_RETRY_INTERVAL_S = 2.0
_GC_AFTER_S = 300.0


@dataclass(slots=True)
class _Entry:
    last_seen: float
    local_ids: frozenset[int]
    last_try: float = 0.0
    match: tuple[UUID, str] | None = None


class LiveIdentityMatcher:
    def __init__(self, get_config: Callable[[], Any]) -> None:
        self._cfg = get_config
        self._visits: dict[UUID, _Entry] = {}
        self._last_gc = 0.0

    async def resolve(
        self, conn, camera_id: str, camera_uuid: UUID, tracks: dict[int, TrackState]
    ) -> dict[UUID, tuple[str, str]]:
        now = time.monotonic()
        if now - self._last_gc >= 60:
            self._visits = {
                k: e for k, e in self._visits.items() if now - e.last_seen <= _GC_AFTER_S
            }
            self._last_gc = now
        out: dict[UUID, tuple[str, str]] = {}
        for tid, rec in tracks.items():
            ids = frozenset(rec.previous_ids | {tid})
            entry = self._visits.get(rec.db_track_id)
            # Tracker counters restart. The visit UUID survives a handover,
            # and a new segment may bring competing face evidence.
            if entry is None or entry.local_ids != ids:
                entry = self._visits[rec.db_track_id] = _Entry(now, ids)
            entry.last_seen = now
            if entry.match is None and now - entry.last_try >= _RETRY_INTERVAL_S:
                entry.last_try = now
                try:
                    hit = await enrolled_match(
                        conn,
                        self._cfg(),
                        camera_id=camera_uuid,
                        local_ids=list(ids),
                        since=datetime.fromtimestamp(rec.first_seen_ns / 1e9, tz=UTC),
                    )
                except Exception:
                    log.exception("live face match failed cam=%s track=%s", camera_id, tid)
                    continue
                if hit is not None:
                    entry.match = hit["global_id"], hit["name"]
            if entry.match is not None:
                gid, name = entry.match
                out[gid] = (name, "face")
        return out
