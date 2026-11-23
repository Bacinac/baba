from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time

from baba_core import setup_logging
from baba_core.runtime import run_service
from home_core.health import HealthMarker
from home_core.tasks import spawn

from baba_recorder.config import RecorderConfig
from baba_recorder.supervisor import RecorderSupervisor

log = logging.getLogger("baba.recorder")

# The freshness window is ten minutes; listing every camera directory each
# marker tick would be most of the probe's cost for nothing.
_HEALTH_CHECK_S = 30.0


async def run(config: RecorderConfig) -> None:
    sup = RecorderSupervisor(config)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await sup.start()

    health = HealthMarker("baba", "recorder")

    async def _health_tick() -> None:
        flowing, checked = True, -_HEALTH_CHECK_S
        while not stop.is_set():
            if time.monotonic() - checked >= _HEALTH_CHECK_S:
                checked = time.monotonic()
                try:
                    flowing, stale, lag = await sup.recording_health()
                except Exception:
                    # A health probe that itself errors must not mask a live loop;
                    # treat as flowing but say so.
                    log.exception("recorder health probe failed")
                    flowing, stale, lag = True, [], {}
                if stale:
                    log.warning(
                        "recorder: nothing written to disk from camera(s) %s", ", ".join(stale)
                    )
                if lag:
                    log.warning(
                        "recorder: index behind the disk for %s",
                        ", ".join(f"{slug} {seconds}s" for slug, seconds in sorted(lag.items())),
                    )
            # Withhold the marker only when the recorder writes NOTHING at all
            # (stuck): a single dead camera or a slow index stays loud in the
            # log above without restarting cameras that are still recording.
            if flowing:
                health.touch()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=5)

    tick = spawn(_health_tick(), name="recorder-health", log=log)

    try:
        await stop.wait()
    finally:
        tick.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await tick
        await sup.stop()


def main() -> None:
    setup_logging("recorder")
    config = RecorderConfig.from_env()
    run_service(run(config))


if __name__ == "__main__":
    main()
