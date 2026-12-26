"""The box ceiling survives a change of light.

Applying a light profile is a FULL sync of a camera's rules: rows the profile
does not name are deleted and the rest are rewritten column by column. A
column the snapshot does not carry is therefore lost at the first dusk.
"""

import asyncio

import asyncpg
from baba_core.light_profiles import apply_settings, capture_profile, load_profile, snapshot_live


def _run(pg: str, body) -> None:
    async def main():
        conn = await asyncpg.connect(pg)
        try:
            await body(conn)
        finally:
            await conn.close()

    asyncio.run(main())


async def _camera(conn) -> str:
    return await conn.fetchval(
        "INSERT INTO cameras (name, slug, stream_url) VALUES ('west', 'west', 'rtsp://cam/main') "
        "RETURNING id"
    )


async def _rule(conn, cam, max_box):
    await conn.execute(
        "INSERT INTO camera_detection_rules (camera_id, class_name, max_box_pct) "
        "VALUES ($1, 'person', $2) "
        "ON CONFLICT (camera_id, class_name) DO UPDATE SET max_box_pct = EXCLUDED.max_box_pct",
        cam,
        max_box,
    )


def test_a_global_rule_has_no_ceiling_until_one_is_set(pg):
    async def body(conn):
        await conn.execute(
            "INSERT INTO detector_global_rules (class_name, min_confidence, enabled) "
            "VALUES ('person', 0.3, true) ON CONFLICT (class_name) DO NOTHING"
        )
        assert (
            await conn.fetchval(
                "SELECT max_box_pct FROM detector_global_rules WHERE class_name = 'person'"
            )
            == 0.0
        )

    _run(pg, body)


def test_each_light_keeps_its_own_ceiling(pg):
    async def body(conn):
        cam = await _camera(conn)
        await _rule(conn, cam, 40.0)
        ir = await capture_profile(conn, cam, "ir")
        assert ir["rules"]["person"]["max_box_pct"] == 40.0

        await _rule(conn, cam, None)
        await conn.execute(
            "UPDATE camera_detection_rules SET min_confidence = 0.5 WHERE camera_id = $1", cam
        )
        normal = await capture_profile(conn, cam, "normal")
        assert normal["rules"]["person"]["max_box_pct"] is None

        await apply_settings(conn, cam, await load_profile(conn, cam, "ir"))
        assert (await snapshot_live(conn, cam))["rules"]["person"]["max_box_pct"] == 40.0
        await apply_settings(conn, cam, await load_profile(conn, cam, "normal"))
        assert (await snapshot_live(conn, cam))["rules"]["person"]["max_box_pct"] is None

    _run(pg, body)


def test_a_profile_from_before_the_ceiling_applies_without_one(pg):
    async def body(conn):
        cam = await _camera(conn)
        await _rule(conn, cam, 40.0)
        old = {
            "stillness_ratio": None,
            "maintain_conf": None,
            "rules": {"person": {"min_confidence": 0.4, "enabled": True, "min_box_pct": 0.0}},
        }
        await apply_settings(conn, cam, old)
        assert (await snapshot_live(conn, cam))["rules"]["person"]["max_box_pct"] is None

    _run(pg, body)
