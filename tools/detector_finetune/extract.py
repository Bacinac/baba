"""Cut archive frames for the moments eval.sql / train.sql chose.

Runs on the recording host inside the ingestor image (it carries ffmpeg),
with the segment archive at /seg:

    docker run --rm -i -v <media>/segments:/seg:ro -v <out>:/out -v <starts.txt>:/starts.txt:ro \\
        -v $PWD/tools/detector_finetune:/t:ro --entrypoint python \\
        ghcr.io/bacinac/baba/ingestor:intel /t/extract.py /out --starts /starts.txt \\
        [--accurate] [--exclude <held-out frames dir>] [--segments 350] < moments.txt

Each line of stdin is cam|kind|epoch; the frame is written as
<cam>__<kind>__<epoch>.jpg, the name every later step reads the camera from.
--starts is starts.sql's output, cam|file|epoch: when each segment's first
frame arrived (`recordings.started_at`). A file's name, YYYY-MM-DD_HH-MM-SS.mp4
in UTC, only holds the second it was opened in.

--accurate decodes to the exact moment (held-out frames); without it the
nearest preceding keyframe is taken, which is ten times faster and what the
training set used. --exclude drops every moment within 15 min of a held-out
frame, so no training frame is a near-copy of one the model is judged on.
--segments adds that many keyframes per camera from random segments.
"""

import argparse
import bisect
import os
import random
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

SEG = Path("/seg")
EXCLUDE_S = 900
SEGMENT_S = 62


def stamp(name: str) -> int:
    return int(datetime.strptime(name[:19], "%Y-%m-%d_%H-%M-%S").replace(tzinfo=UTC).timestamp())


def held_out(frames: Path | None) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    if frames:
        for f in os.listdir(frames):
            cam, _, ts = Path(f).stem.split("__")
            out.setdefault(cam, []).append(int(ts))
    return out


def grab(src: Path, offset: float, dst: Path, accurate: bool) -> bool:
    seek = (
        ["-ss", str(max(0.0, offset))]
        if accurate
        else ["-skip_frame", "nokey", "-noaccurate_seek", "-ss", str(max(0.0, offset - 1))]
    )
    r = subprocess.run(
        ["ffmpeg", "-v", "error", *seek, "-i", str(src), "-frames:v", "1", "-q:v", "2", str(dst)],
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode or not dst.exists():
        print("fail", dst.name, r.stderr[-200:], file=sys.stderr)
        return False
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--accurate", action="store_true")
    ap.add_argument("--exclude", type=Path)
    ap.add_argument("--segments", type=int, default=0)
    ap.add_argument("--starts", type=Path, required=True)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    excl = held_out(args.exclude)
    moments = [ln.strip().split("|") for ln in sys.stdin if ln.strip()]
    cams = sorted(
        {m[0] for m in moments} | ({c.name for c in SEG.iterdir()} if args.segments else set())
    )
    segs = {c: sorted(f for f in os.listdir(SEG / c) if f.endswith(".mp4")) for c in cams}
    indexed: dict[str, list[tuple[float, str]]] = {c: [] for c in cams}
    for ln in args.starts.read_text().splitlines():
        cam, name, at = ln.split("|")
        if cam in indexed and (SEG / cam / name).exists():
            indexed[cam].append((float(at), name))
    for rows in indexed.values():
        rows.sort()
    starts = {c: [at for at, _ in indexed[c]] for c in cams}

    def near_held_out(cam: str, ts: int) -> bool:
        return any(abs(ts - e) < EXCLUDE_S for e in excl.get(cam, ()))

    ok = skip = fail = 0
    for cam, kind, ts_s in moments:
        ts = int(ts_s)
        i = bisect.bisect_right(starts[cam], ts) - 1
        if near_held_out(cam, ts) or i < 0 or ts - starts[cam][i] > SEGMENT_S:
            skip += 1
            continue
        dst = args.out / f"{cam}__{kind}__{ts}.jpg"
        if dst.exists() or grab(
            SEG / cam / indexed[cam][i][1], ts - starts[cam][i], dst, args.accurate
        ):
            ok += 1
        else:
            fail += 1
    for cam in cams if args.segments else ():
        order = list(segs[cam])
        random.Random("ft2" + cam).shuffle(order)
        n = 0
        for f in order:
            if n >= args.segments:
                break
            ts = stamp(f) + 25
            if near_held_out(cam, ts):
                continue
            dst = args.out / f"{cam}__seg__{ts}.jpg"
            if dst.exists() or grab(SEG / cam / f, 25 + 1, dst, accurate=False):
                ok += 1
                n += 1
            else:
                fail += 1
    print(f"frames {ok}, skipped {skip}, failed {fail}")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
