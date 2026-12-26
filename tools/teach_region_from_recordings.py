"""Teach a scene region from footage it has already recorded.

A region classifies against a handful of DINOv2 prototypes, and every one of
this system's place regions was taught in a single sitting in daylight — west
P1 owned exactly one example of an empty spot, shed P1 three, all from one July
morning.

    python teach_region_from_recordings.py shed P2 \\
        --teach present=2026-12-07@22:55,2026-12-08@03:00 \\
        --teach empty=2026-12-07@19:00

With `--holdout` it writes nothing. The moments to teach and the held-out
moments are embedded through the same capture path with `keep: false`, and every
held-out moment is read against the region's prototypes as they stand (before)
and with the taught ones added (after), so a set of references is measured on
nights it never saw before any of it reaches the region:

    python teach_region_from_recordings.py shed P2 \\
        --teach present=... --teach empty=... \\
        --holdout present=2026-12-04@21:41,2026-12-09@23:00 \\
        --holdout empty=2026-12-05@22:00

Check the footage before you name it. The registry is not proof: on 02.-03.09
west P3 stood over a red car all night that no episode knew about, and teaching
those frames as `empty` would have been the exact mistake this tool makes easy.
Under IR the regions are choosing between two things they have never seen,
which is where the twenty phantom nightly occupancies came from, and why shed
P1 sat at `present` across a real departure.

Nothing had to be waited for: the recorder keeps every camera 24/7, and P1
stood empty from 31.07 to 16.08. The evaluator can already embed a region from
a recorded moment (`baba.rpc.state.capture` with `at`), so the prototypes are
harvested from the days that are already on disk.

A moment is `YYYY-MM-DD@hour` (on the half hour), `@hour:minute` when the
state lasts minutes rather than hours (a car that stood for half an hour has no
:30 to be sampled at), or `@hour:minute:second` when it lasts seconds (the gate
stands open for twenty). The date is spelled out because the month used to be a
literal in this file, which quietly aimed every harvest at August from the
moment September started.
"""

import argparse
import asyncio
import json
import os
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import asyncpg
import nats
import nats.errors
import numpy as np
from baba_core.pgvector import parse_vector
from baba_core.wire import SUBJECT_STATE_CAPTURE
from baba_state_evaluator.__main__ import read_region

LOCAL = ZoneInfo("Europe/Zagreb")


def moments(spec: str) -> list[datetime]:
    out = []
    for day_hour in spec.split(","):
        day, hm = day_hour.split("@")
        y, mo, d = (int(x) for x in day.split("-"))
        h, _, ms = hm.partition(":")
        m, _, sec = ms.partition(":")
        out.append(datetime(y, mo, d, int(h), int(m or 30), int(sec or 0), tzinfo=LOCAL))
    return out


def labelled(pairs: list[str]) -> list[tuple[str, datetime]]:
    out = []
    for pair in pairs:
        label, _, spec = pair.partition("=")
        if not label or not spec:
            raise SystemExit(f"expected LABEL=MOMENTS, got {pair!r}")
        out += [(label, at) for at in moments(spec)]
    return out


async def capture(nc, rid, label: str, at: datetime, keep: bool) -> dict:
    req = {
        "region_id": str(rid),
        "state_label": label,
        "at": at.astimezone(UTC).isoformat(),
        "keep": keep,
    }
    try:
        resp = await nc.request(SUBJECT_STATE_CAPTURE, json.dumps(req).encode(), timeout=90)
        return json.loads(resp.data)
    except (nats.errors.Error, ValueError) as e:
        return {"error": f"request failed: {e}"}


async def teach(nc, slug, region_name, rid, teach_at) -> None:
    ok = bad = 0
    for label, at in teach_at:
        r = await capture(nc, rid, label, at, keep=True)
        if r.get("error"):
            print(f"  {label:8} {at:%d.%m %H:%M}  {r['error']}")
            bad += 1
        else:
            ok += 1
            print(f"  {label:8} {at:%d.%m %H:%M}  ok  {r['crop_path']}")
    print(f"{slug}/{region_name}: {ok} captured, {bad} failed")


async def holdout(nc, pool, region, teach_at, hold_at) -> None:
    rows = await pool.fetch(
        "SELECT state_label, embedding::text AS e FROM scene_region_prototypes"
        " WHERE region_id = $1 AND embedding IS NOT NULL",
        region["id"],
    )
    before = [(r["state_label"], parse_vector(r["e"])) for r in rows]
    taught = []
    for label, at in teach_at:
        r = await capture(nc, region["id"], label, at, keep=False)
        if r.get("error"):
            print(f"  teach {label:8} {at:%d.%m %H:%M}  {r['error']} — left out")
            continue
        taught.append((label, np.asarray(r["vector"], dtype=np.float32)))
    after = before + taught
    states = list(region["states"])
    margin = float(region["unknown_margin"])
    print(f"{len(before)} references now, {len(taught)} candidates; unknown_margin={margin:.2f}")
    right = {"before": 0, "after": 0}
    n = 0
    for label, at in hold_at:
        r = await capture(nc, region["id"], label, at, keep=False)
        if r.get("error"):
            print(f"  {label:8} {at:%d.%m %H:%M}  {r['error']}")
            continue
        vec = np.asarray(r["vector"], dtype=np.float32)
        n += 1
        line = f"  {label:8} {at:%d.%m %H:%M}"
        for name, protos in (("before", before), ("after", after)):
            said, dist, _ = read_region(r["contrast"], vec, protos, states, margin)
            right[name] += said == label
            line += f"   {name}: {said:8} d={dist:.3f}"
        print(line)
    print(f"held out {n}: right before {right['before']}, after {right['after']}")


async def main():
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("camera")
    ap.add_argument("region")
    ap.add_argument("--teach", action="append", required=True, metavar="LABEL=MOMENTS")
    ap.add_argument(
        "--holdout",
        action="append",
        metavar="LABEL=MOMENTS",
        help="measure on these moments and write nothing",
    )
    args = ap.parse_args()

    pool = await asyncpg.create_pool(
        host=os.environ["POSTGRES_HOST"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        database=os.environ["POSTGRES_DB"],
        min_size=1,
        max_size=2,
    )
    region = await pool.fetchrow(
        "SELECT sr.id, sr.states, sr.unknown_margin FROM scene_regions sr"
        " JOIN cameras c ON c.id = sr.camera_id WHERE c.slug = $1 AND sr.name = $2",
        args.camera,
        args.region,
    )
    assert region, f"no region {args.camera}/{args.region}"
    teach_at = labelled(args.teach)
    nc = await nats.connect(os.environ.get("BABA_NATS_URL", "nats://nats:4222"), name="harvest")
    try:
        if args.holdout:
            await holdout(nc, pool, region, teach_at, labelled(args.holdout))
        else:
            await teach(nc, args.camera, args.region, region["id"], teach_at)
    finally:
        await nc.drain()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
