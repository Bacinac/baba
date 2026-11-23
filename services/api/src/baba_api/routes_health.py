"""The host's safety nets — the unhealthy-container watchdog and the DR backup.

Both run on the host, outside every container (scripts/heal-unhealthy.sh on a
one-minute timer, scripts/backup.sh on the backup timer), and each writes a
small JSON report into the api's state directory after every run. Before these
reports the only trace of a watchdog that gave up on a service was a journald
line nobody reads; production ran a day with the recorder given up on and no
one knew.

This module reads those reports and says what they mean:

- GET /system/health — for the System page.
- `baba.health` on the bus — the same snapshot, on start and every 60 s, so the
  DIDA mirror can show it and tell someone. A snapshot, not a delta, for the
  same reason as `baba.state.*`: a dropped message is corrected by the next.

The reports' own timestamps are the heartbeat: a watchdog report older than a
few ticks means the watchdog itself stopped, and a backup past its next due
run means the timer stopped firing. Both are reported as such, never as fine.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from baba_core.task_owner import TaskOwner
from fastapi import APIRouter, Request
from pydantic import BaseModel

log = logging.getLogger(__name__)

health_router = APIRouter(tags=["system"])

SUBJECT = "baba.health"
PUBLISH_INTERVAL_S = 60.0
WATCHDOG_REPORT = "healwatch.json"
BACKUP_REPORT = "backup.json"
# The watchdog's timer fires every 60 s; five missed ticks is not jitter.
WATCHDOG_STALE_AFTER = timedelta(minutes=5)
# A run takes minutes and Persistent= catches up after a reboot, so an hour
# past the due time is a timer that did not fire.
BACKUP_GRACE = timedelta(hours=1)


class WatchdogContainer(BaseModel):
    name: str
    restarts: int
    first_restart: datetime
    last_restart: datetime
    gave_up: bool


class WatchdogHealth(BaseModel):
    # off: no report at all — the watchdog is not installed on this host.
    # stale: it reported once and then stopped.
    state: Literal["ok", "restarting", "gave_up", "stale", "off"]
    at: datetime | None = None
    window_s: int | None = None
    max_restarts: int | None = None
    containers: list[WatchdogContainer] = []


class BackupHealth(BaseModel):
    # none: no backup has ever run on this host — never shown as fine.
    state: Literal["ok", "failed", "overdue", "none"]
    at: datetime | None = None
    error: str | None = None
    last_ok_at: datetime | None = None
    last_ok_archive: str | None = None
    last_ok_bytes: int | None = None
    next_at: datetime | None = None


class SystemHealth(BaseModel):
    at: datetime
    ok: bool
    watchdog: WatchdogHealth
    backup: BackupHealth


def _read_report(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        log.warning("health: %s is not JSON — treating it as missing", path)
        return None
    return data if isinstance(data, dict) else None


def watchdog_health(report: dict[str, Any] | None, now: datetime) -> WatchdogHealth:
    if report is None:
        return WatchdogHealth(state="off")
    w = WatchdogHealth.model_validate({**report, "state": "ok"})
    if w.at is None or now - w.at > WATCHDOG_STALE_AFTER:
        w.state = "stale"
    elif any(c.gave_up for c in w.containers):
        w.state = "gave_up"
    elif w.containers:
        w.state = "restarting"
    return w


def backup_health(report: dict[str, Any] | None, now: datetime) -> BackupHealth:
    if report is None:
        return BackupHealth(state="none")
    ok = bool(report.get("ok"))
    b = BackupHealth.model_validate({**report, "state": "ok"})
    if b.next_at is None or now > b.next_at + BACKUP_GRACE:
        # No next run on record means the schedule is off: no copy is coming.
        b.state = "overdue"
    elif not ok:
        b.state = "failed"
    return b


def system_health(state_dir: Path, now: datetime | None = None) -> SystemHealth:
    now = now or datetime.now(UTC)
    watchdog = watchdog_health(_read_report(state_dir / WATCHDOG_REPORT), now)
    backup = backup_health(_read_report(state_dir / BACKUP_REPORT), now)
    return SystemHealth(
        at=now,
        ok=watchdog.state in ("ok", "restarting") and backup.state == "ok",
        watchdog=watchdog,
        backup=backup,
    )


@health_router.get("/system/health", response_model=SystemHealth)
async def get_system_health(request: Request) -> SystemHealth:
    return system_health(request.app.state.config.state_dir)


class HealthBridge:
    """Publishes the snapshot on `baba.health` at start and every minute."""

    def __init__(self, nc, state_dir: Path) -> None:
        self._nc = nc
        self._state_dir = state_dir
        self._tasks = TaskOwner("api-health-bridge", log)

    async def start(self) -> None:
        self._tasks.spawn(self._loop())
        log.info("health→NATS bridge publishing %s every %.0f s", SUBJECT, PUBLISH_INTERVAL_S)

    async def _loop(self) -> None:
        while True:
            try:
                snapshot = system_health(self._state_dir)
                await self._nc.publish(SUBJECT, snapshot.model_dump_json().encode())
            except Exception:
                log.exception("health bridge: publish failed")
            await asyncio.sleep(PUBLISH_INTERVAL_S)

    async def stop(self) -> None:
        await self._tasks.stop()
