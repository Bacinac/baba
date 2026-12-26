"""The time a frame is published with is the frame's own (A1.21).

The ingestor stamped a frame with the moment it published it, later than the
frame by the decode. Samples and tracks took that for the time of the picture,
and whoever then cut the recording by it looked 1.4 to 2 s too late: of five
faces the ring had seen, a re-read at the sample's time found none.
"""

import asyncio
import logging
import uuid

import numpy as np
from baba_core.video import DecoderCapabilities, VideoDecoder
from baba_ingestor.config import CameraSpec
from baba_ingestor.worker import CameraWorker

ARRIVED_NS = 1_796_990_000_000_000_000


def _decoder(times):
    class Decoder(VideoDecoder):
        capabilities = DecoderCapabilities(name="fake", hardware_accelerated=False)

        @classmethod
        def is_available(cls):
            return True

        async def open(self, config):
            pass

        async def frames(self, stop):
            for t in times:
                yield np.zeros((4, 6, 3), dtype=np.uint8), t

        async def close(self):
            pass

    return Decoder


class _Publisher:
    def __init__(self):
        self.sent = []

    async def publish(self, sequence, timestamp_ns, pixels, pts_ns=0):
        self.sent.append((sequence, timestamp_ns, pts_ns))


def _stream(times):
    async def main():
        slug = f"t{uuid.uuid4().hex[:10]}"
        worker = CameraWorker(
            CameraSpec(
                id="0",
                slug=slug,
                stream_url="rtsp://unused",
                target_fps=4,
                downscale_max_edge=0,
                idle_fps=None,
            ),
            "nats://unused",
            _decoder(times),
        )
        publisher = _Publisher()
        try:
            await worker._stream_once(publisher, False, 0)
        finally:
            if worker._ring is not None:
                worker._ring.close()
        return publisher.sent

    return asyncio.run(main())


def test_a_frame_is_published_with_the_time_its_packet_arrived():
    times = [ARRIVED_NS, ARRIVED_NS + 250_000_000]
    assert _stream(times) == [(0, times[0], times[0]), (1, times[1], times[1])]


def test_a_frame_without_its_time_ends_the_session_unpublished(caplog):
    with caplog.at_level(logging.ERROR, logger="baba_ingestor.worker"):
        assert _stream([ARRIVED_NS, 0, ARRIVED_NS + 500_000_000]) == [(0, ARRIVED_NS, ARRIVED_NS)]
    assert "gave a frame without its time" in caplog.text
