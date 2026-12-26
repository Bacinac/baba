"""NVIDIA NVDEC video decoder via an ffmpeg subprocess.

libav runs inside a separate ffmpeg process and the ingestor only reads
fixed-size NV12 blobs from a pipe. That keeps the per-RTP-packet demux off the
Python ↔ C boundary — which a PyAV demuxer crossed for every packet, measured
at ~85% of active CPU on a 7-camera load with go2rtc upstream.

Pipeline (all stages in the ffmpeg process):

  RTSP/TCP  →  libavformat demux  →  hevc_cuvid/h264_cuvid (NVDEC silicon)
              →  scale_cuda (GPU resize)
              →  hwdownload + format=nv12 (GPU→host, no colour conversion)
              →  rawvideo on stdout

Rate limiting and downscaling happen inside the ffmpeg pipeline; the caller
doesn't need to re-do that work. YUV→RGB happens in the detector's nv12-baked
graph on the GPU. All the vendor-neutral machinery (ffprobe, the argv, frame
times, subprocess lifecycle, frame reads) lives in baba_core.ffmpeg_decoder —
this module only supplies the CUDA hwaccel options, scaler and codec map.
"""

from __future__ import annotations

import logging
import shutil
import subprocess

from baba_core.ffmpeg_decoder import FFmpegSubprocessDecoder
from baba_core.video import DecoderCapabilities

log = logging.getLogger(__name__)


# Source codec name (as reported by ffprobe) → cuvid decoder.
_CUVID_DECODERS = {
    "h264": "h264_cuvid",
    "hevc": "hevc_cuvid",
    "av1": "av1_cuvid",
    "vp9": "vp9_cuvid",
    "vp8": "vp8_cuvid",
    "mpeg2video": "mpeg2_cuvid",
    "mpeg4": "mpeg4_cuvid",
}


class FFmpegNvdecNV12Decoder(FFmpegSubprocessDecoder):
    capabilities = DecoderCapabilities(
        name="ffmpeg-nvdec-nv12",
        hardware_accelerated=True,
        output_pixel_format="nv12",
    )

    @classmethod
    def is_available(cls) -> bool:
        """Available iff ffmpeg is on PATH and was built with cuvid. The
        runtime CUDA driver only matters at open() time — if it's missing,
        the spawned ffmpeg will print an error and exit, which the worker's
        outer reconnect loop handles."""
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            return False
        try:
            result = subprocess.run(
                [ffmpeg, "-hide_banner", "-decoders"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except OSError, subprocess.SubprocessError:
            return False
        return result.returncode == 0 and "h264_cuvid" in result.stdout

    def _decoder_for_codec(self, codec: str) -> str | None:
        return _CUVID_DECODERS.get(codec)

    def _hwaccel_args(self, *, hw_decoder: str, options: dict[str, str]) -> list[str]:
        return ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-c:v", hw_decoder]

    def _scale_filters(self, out_w: int, out_h: int) -> list[str]:
        return [f"scale_cuda={out_w}:{out_h}", "hwdownload"]
