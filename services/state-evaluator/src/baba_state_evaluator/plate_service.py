"""The plate reader as a process of its own.

It shares the state evaluator's image, because both decode native recorded
frames, but not its process. A plate read that outlives its native deadline
exits the process it runs in, and inside the state evaluator that took scene
evaluation (gate, doors, places) down with it — on 22.11 for about twelve
minutes. Here it takes down only the reader.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from pathlib import Path

import asyncpg
from baba_core import StatsCollector, drain_quietly, dsn_from_env, setup_logging
from baba_core.nats_conn import connect as nats_connect
from baba_core.plate_stack import make_plate_stack
from baba_core.runtime import run_service
from home_core.health import HealthMarker
from home_core.tasks import spawn

from baba_state_evaluator.plate_reader import PlateReader

log = logging.getLogger(__name__)

SERVICE = "plate-reader"


async def _run() -> None:
    # Opt-in, because the weights are BYOM (see plate_stack): a deployment that
    # has named neither model reads no plates and says so on the System page.
    # One that named them and cannot load them is broken, and reading plates
    # is all this process does, so it exits instead of idling as "off".
    detector_key = os.environ.get("BABA_PLATE_DETECTOR", "").strip()
    ocr_key = os.environ.get("BABA_PLATE_OCR", "").strip()
    stack = make_plate_stack(
        detector_key,
        ocr_key,
        models_dir=Path(os.environ.get("BABA_MODELS_PATH", "/models")),
    )
    if stack is None and (detector_key or ocr_key):
        raise SystemExit(
            f"plate reading is configured (detector={detector_key!r}, "
            f"ocr={ocr_key!r}) but the models did not load — see above"
        )
    stats = StatsCollector(service=SERVICE)
    stats.set_label("plates", "on" if stack else "off")
    pool = await asyncpg.create_pool(dsn_from_env(), min_size=1, max_size=2)
    nc = await nats_connect(os.environ.get("BABA_NATS_URL", "nats://nats:4222"),
                            name=SERVICE)
    await stats.start(nc)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    tasks = [spawn(HealthMarker("baba", SERVICE).run_loop(),
                   name=f"{SERVICE}-health", log=log)]
    if stack is not None:
        media_root = Path(os.environ.get("BABA_MEDIA_PATH", "/media"))
        reader = PlateReader(pool, media_root, stack)
        tasks.append(spawn(reader.run(stop), name=f"{SERVICE}-sweep"))

    await stop.wait()
    for t in tasks:
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t
    await stats.stop()
    try:
        await drain_quietly(nc)
    except Exception:
        log.exception("nats drain raised during shutdown — ignored")
    await pool.close()


def main() -> None:
    setup_logging(SERVICE)
    run_service(_run())


if __name__ == "__main__":
    main()
