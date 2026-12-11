"""What the host's watchdog and backup reports mean on the System page and on
`baba.health`: a stopped watchdog, a backup that never ran, one that failed and
one whose timer stopped firing are each reported as such, never as fine — and
neither is a camera that sends no picture."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

from baba_api import routes_health
from baba_api.__main__ import build_app
from baba_api.auth import AuthUser, current_user
from baba_api.config import ApiConfig
from baba_api.routes_health import CameraHealth, HealthBridge, system_health
from fastapi.testclient import TestClient

NOW = datetime(2026, 11, 23, 20, 0, tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _watchdog(tmp_path, at: datetime, *containers: dict) -> None:
    (tmp_path / "healwatch.json").write_text(json.dumps(
        {"at": _iso(at), "window_s": 1800, "max_restarts": 3, "containers": list(containers)}
    ))


def _container(name: str, restarts: int, gave_up: bool) -> dict:
    return {"name": name, "restarts": restarts, "first_restart": _iso(NOW - timedelta(minutes=20)),
            "last_restart": _iso(NOW - timedelta(minutes=5)), "gave_up": gave_up}


def _backup(tmp_path, *, ok: bool, next_at: datetime | None, last_ok: bool = True) -> None:
    (tmp_path / "backup.json").write_text(json.dumps({
        "at": _iso(NOW - timedelta(hours=2)), "ok": ok,
        "error": None if ok else "container baba-postgres not running",
        "last_ok_at": _iso(NOW - timedelta(days=1)) if last_ok else None,
        "last_ok_archive": "baba-backup-20261122T000000Z.tar.gz" if last_ok else None,
        "last_ok_bytes": 70_000_000 if last_ok else None,
        "next_at": _iso(next_at) if next_at else None,
    }))


def test_a_host_with_no_reports_is_not_fine(tmp_path):
    h = system_health(tmp_path, [], NOW)
    assert h.watchdog.state == "off"
    assert h.backup.state == "none"
    assert not h.ok


def test_all_quiet_is_ok(tmp_path):
    _watchdog(tmp_path, NOW - timedelta(seconds=40))
    _backup(tmp_path, ok=True, next_at=NOW + timedelta(hours=4))
    h = system_health(tmp_path, [], NOW)
    assert (h.watchdog.state, h.backup.state, h.ok) == ("ok", "ok", True)


def test_a_container_given_up_on_is_named(tmp_path):
    _watchdog(tmp_path, NOW, _container("baba-recorder", 3, True), _container("baba-api", 1, False))
    _backup(tmp_path, ok=True, next_at=NOW + timedelta(hours=4))
    h = system_health(tmp_path, [], NOW)
    assert h.watchdog.state == "gave_up"
    assert [c.name for c in h.watchdog.containers if c.gave_up] == ["baba-recorder"]
    assert not h.ok


def test_restarts_below_the_breaker_are_shown_but_not_a_fault(tmp_path):
    _watchdog(tmp_path, NOW, _container("baba-recorder", 1, False))
    _backup(tmp_path, ok=True, next_at=NOW + timedelta(hours=4))
    h = system_health(tmp_path, [], NOW)
    assert h.watchdog.state == "restarting"
    assert h.ok


def test_a_watchdog_that_stopped_writing_is_stale(tmp_path):
    _watchdog(tmp_path, NOW - timedelta(minutes=6))
    assert system_health(tmp_path, [], NOW).watchdog.state == "stale"


def test_a_failed_backup_keeps_the_last_good_copy(tmp_path):
    _backup(tmp_path, ok=False, next_at=NOW + timedelta(hours=4))
    b = system_health(tmp_path, [], NOW).backup
    assert b.state == "failed"
    assert b.error == "container baba-postgres not running"
    assert b.last_ok_archive == "baba-backup-20261122T000000Z.tar.gz"


def test_a_backup_past_its_due_run_is_overdue(tmp_path):
    _backup(tmp_path, ok=True, next_at=NOW - timedelta(hours=2))
    assert system_health(tmp_path, [], NOW).backup.state == "overdue"


def test_a_backup_with_its_schedule_off_is_overdue(tmp_path):
    _backup(tmp_path, ok=True, next_at=None)
    assert system_health(tmp_path, [], NOW).backup.state == "overdue"


def test_a_camera_without_a_picture_is_not_fine(tmp_path):
    """West lay dark for 38 hours with every container healthy: a camera that
    sends nothing is a fault of the whole, named with since when."""
    _watchdog(tmp_path, NOW - timedelta(seconds=40))
    _backup(tmp_path, ok=True, next_at=NOW + timedelta(hours=4))
    dark_since = NOW - timedelta(hours=38)
    cameras = [
        CameraHealth(id=UUID(int=1), name="Gate", online=True),
        CameraHealth(id=UUID(int=2), name="West", online=False, since=dark_since),
    ]
    h = system_health(tmp_path, cameras, NOW)
    assert not h.ok
    assert [(c.name, c.since) for c in h.cameras if not c.online] == [("West", dark_since)]
    cameras[1] = CameraHealth(id=UUID(int=2), name="West", online=True, since=NOW)
    assert system_health(tmp_path, cameras, NOW).ok


def test_an_unreadable_report_counts_as_missing(tmp_path):
    (tmp_path / "backup.json").write_text("{half")
    assert system_health(tmp_path, [], NOW).backup.state == "none"


class _Pool:
    """West's last word in Activity is `camera_offline`; Gate never had one."""

    async def fetch(self, sql, *args):
        assert "WHERE c.enabled" in sql
        return [
            {"id": UUID(int=1), "name": "Gate", "kind": None, "at": None},
            {"id": UUID(int=2), "name": "West", "kind": "camera_offline",
             "at": datetime(2026, 12, 9, 6, 33, 51, tzinfo=UTC)},
        ]


class _Bus:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes]] = []

    async def publish(self, subject: str, payload: bytes) -> None:
        self.sent.append((subject, payload))


def test_the_bridge_publishes_the_snapshot_at_start(tmp_path, monkeypatch):
    monkeypatch.setattr(routes_health, "PUBLISH_INTERVAL_S", 3600.0)
    _watchdog(tmp_path, datetime.now(UTC), _container("baba-recorder", 3, True))

    async def run() -> list[tuple[str, bytes]]:
        bus = _Bus()
        bridge = HealthBridge(bus, tmp_path, _Pool())
        await bridge.start()
        for _ in range(50):
            if bus.sent:
                break
            await asyncio.sleep(0.01)
        await bridge.stop()
        return bus.sent

    sent = asyncio.run(run())
    assert len(sent) == 1
    subject, payload = sent[0]
    body = json.loads(payload)
    assert subject == "baba.health"
    assert body["watchdog"]["state"] == "gave_up"
    assert body["backup"]["state"] == "none"
    assert [(c["name"], c["online"]) for c in body["cameras"]] == [("Gate", True), ("West", False)]
    assert body["cameras"][1]["since"].startswith("2026-12-09T06:33:51")
    assert body["ok"] is False


def test_the_system_page_reads_the_reports_from_the_api_state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("POSTGRES_PASSWORD", "unused")
    monkeypatch.setenv("BABA_STATE_PATH", str(tmp_path))
    _watchdog(tmp_path, datetime.now(UTC), _container("baba-recorder", 3, True))
    app = build_app(ApiConfig.from_env())
    app.state.pool = _Pool()
    app.dependency_overrides[current_user] = lambda: AuthUser(
        id=UUID(int=1), username="viewer", role="viewer"
    )
    r = TestClient(app).get("/system/health")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["watchdog"]["containers"][0]["name"] == "baba-recorder"
    assert body["watchdog"]["state"] == "gave_up"
    assert body["backup"]["state"] == "none"
