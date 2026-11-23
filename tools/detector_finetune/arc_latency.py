"""Median and p90 inference time of ONNX detectors on the Arc, interleaved so
the live load on the same GPU weighs on every candidate alike.

    docker run --rm --device /dev/dri --group-add <render gid> -v <dir>:/b:ro \\
        -v $PWD/tools/detector_finetune:/t:ro --entrypoint python \\
        ghcr.io/bacinac/baba/detector:intel /t/arc_latency.py /b/live.onnx /b/candidate.onnx
"""

import statistics
import sys
import time

import numpy as np
import openvino as ov

ROUNDS, WARMUP, RUNS = 6, 5, 20


def main() -> None:
    core = ov.Core()
    print(core.get_property("GPU", "FULL_DEVICE_NAME"), ov.__version__)
    compiled = {}
    for path in sys.argv[1:]:
        net = core.read_model(path)
        shape = net.inputs[0].get_partial_shape()
        if shape.is_dynamic:
            sys.exit(f"{path}: dynamic input {shape}; export it at the size it will run")
        x = np.random.rand(*(d.get_length() for d in shape)).astype(np.float32)
        model = core.compile_model(net, "GPU", {"INFERENCE_PRECISION_HINT": "f16",
                                                "PERFORMANCE_HINT": "LATENCY"})
        compiled[path] = (model.create_infer_request(), x)
    times: dict[str, list[float]] = {p: [] for p in compiled}
    for _ in range(ROUNDS):
        for path, (req, x) in compiled.items():
            for _ in range(WARMUP):
                req.infer({0: x})
            for _ in range(RUNS):
                t = time.perf_counter()
                req.infer({0: x})
                times[path].append((time.perf_counter() - t) * 1000)
    for path, v in times.items():
        v.sort()
        print(f"{path.rsplit('/', 1)[-1]:32s} median {statistics.median(v):6.1f} ms"
              f"  p90 {v[int(len(v) * 0.9)]:6.1f} ms")


if __name__ == "__main__":
    main()
