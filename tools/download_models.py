"""Fetch default BABA models from upstream into BABA_MODELS_HOST.

Run via tools/download_models.sh (uses a throwaway python:3.14-slim container
so the host stays clean).

Downloads the full DETR-family detector zoo + DINOv2 embedder, all
Apache-2.0 / commercial-friendly. The active default is selected via
BABA_DETECTOR_MODEL; the frontend will (later) let the user switch
without re-downloading.

Every file is fetched at a pinned commit and checked against its sha256,
and a file already on disk is checked the same way before it is skipped.
Moving a pin means new revision AND new sha256 together, read from the Hub
(`/api/models/<repo>/paths-info/<revision>` gives the LFS sha256).

This script intentionally does NOT pull Ultralytics YOLO — those are
AGPL-3.0 and a commercial-use risk; user-supplied only.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("baba.tools.download")


@dataclass(slots=True, frozen=True)
class ModelSpec:
    target_name: str
    repo: str
    # A commit SHA, never a branch: content at a commit is immutable on the
    # Hub, and with the sha256 of every file below it turns an upstream
    # force-push, a swapped file or a truncated copy into a refused install
    # instead of a different model that loads without complaint.
    revision: str
    # Repo path -> sha256, one entry for onnx_file and one per sidecar.
    sha256: dict[str, str]
    onnx_file: str = "onnx/model.onnx"
    sidecars: tuple[str, ...] = ("config.json", "preprocessor_config.json")

    def files(self) -> tuple[str, ...]:
        return (self.onnx_file, *self.sidecars)


def _hf_onnx(
    target_name: str, repo: str, revision: str, *, model: str, config: str, preprocessor: str
) -> ModelSpec:
    """An onnx-community export: onnx/model.onnx plus the two transformers
    configs beside it."""
    return ModelSpec(
        target_name,
        repo,
        revision,
        {
            "onnx/model.onnx": model,
            "config.json": config,
            "preprocessor_config.json": preprocessor,
        },
    )


def _single(target_name: str, repo: str, revision: str, onnx_file: str, sha256: str) -> ModelSpec:
    return ModelSpec(
        target_name, repo, revision, {onnx_file: sha256}, onnx_file=onnx_file, sidecars=()
    )


_DETR_PREPROCESSOR = "cd38cd59999e7a95d68e487fbe5132df3d4e5c32a0836add57e6126ba0c4eaf1"
_DINOV2_PREPROCESSOR = "14e780d86fa1861f8751f868d7f45425b5feb55c38ca26f152ca5097ab30f828"


# SAM2 — Segment Anything 2 (Apache 2.0). Used by the api service to
# refine VLM-suggested zone polygons into pixel-perfect masks. Standard
# Meta-style encoder/decoder split.
SAM2_MODELS: list[ModelSpec] = [
    _single(
        "sam2-hiera-tiny-encoder.onnx",
        "vietanhdev/segment-anything-2-onnx-models",
        "071f58077599431edd0e5d2ac52ecca4c78f1cab",
        "sam2_hiera_tiny.encoder.onnx",
        "4cc015ee18520e93f8c7ddfeaca7436039daaaaf19721b4b96a8810a805e82f7",
    ),
    _single(
        "sam2-hiera-tiny-decoder.onnx",
        "vietanhdev/segment-anything-2-onnx-models",
        "071f58077599431edd0e5d2ac52ecca4c78f1cab",
        "sam2_hiera_tiny.decoder.onnx",
        "f5a4bd656c143899fb7f52d64ed81e6f6aeb37d477a0b6da50146ac7cf2187bf",
    ),
]


# Detectors — DETR-family, all Apache 2.0 upstream, NMS-free.
# All ship as multiple precisions (model.onnx, model_fp16.onnx, model_int8.onnx)
# in the same HF repo; we mirror FP32 by default — backends quantize at load.
DETECTORS: list[ModelSpec] = [
    # RT-DETRv2 — most-downloaded DETR family on HF. Default for BABA.
    _hf_onnx(
        "rtdetrv2-r18.onnx",
        "onnx-community/rtdetr_v2_r18vd-ONNX",
        "936f90b6a476c6da4dfe053fc521af55285976ba",
        model="583a236ac21c95a7fd94f284fc21485e42355bfef82c27011ba78fbc09ee87e2",
        config="2146837ddc24e4ab5e7c39d96ffe986d1d9048fdd4d02b37a0af5b59b17821c1",
        preprocessor=_DETR_PREPROCESSOR,
    ),
    _hf_onnx(
        "rtdetrv2-r34.onnx",
        "onnx-community/rtdetr_v2_r34vd-ONNX",
        "2c67bebb4849274f93c82397b5663d299c7247d1",
        model="63e74b5185eb6d510ef68aaeff31deb110e7b6943e1e6b615080974aae015133",
        config="bc359abd0826d678081a226bc297aad626045978868ca47e9ee3088b3c855b51",
        preprocessor=_DETR_PREPROCESSOR,
    ),
    _hf_onnx(
        "rtdetrv2-r50.onnx",
        "onnx-community/rtdetr_v2_r50vd-ONNX",
        "1699ea019e5570bb7283d80ee9a9e42d6245436f",
        model="d6d5ce9f633189539bc892c70b6a60120a32a9799798811daeb8456f9b9e2c15",
        config="9d39bfb380bcd9144bed18aa9b9d5b1aa64be7b09850b761e24d0de4098a3fa7",
        preprocessor=_DETR_PREPROCESSOR,
    ),
    _hf_onnx(
        "rtdetrv2-r101.onnx",
        "onnx-community/rtdetr_v2_r101vd-ONNX",
        "20760ebd6e97f223ce139bcf9c30ba993dfe953b",
        model="238e94ddfdf6b478968e9bb4157bb49456bf384e61ad284646820fd06f650be2",
        config="d62fd31028711fdaa31ba1498ecd6c462be7c1f2d95fc31cec5cdead6a1b929e",
        preprocessor=_DETR_PREPROCESSOR,
    ),
    # D-FINE COCO — newer, smaller, faster at same mAP than RT-DETR for n/s sizes
    _hf_onnx(
        "d-fine-n.onnx",
        "onnx-community/dfine_n_coco-ONNX",
        "380d2839c327efaf65dd0fe0c2c10ab7fadd5473",
        model="0f684f409618ee8a822410e754a29caa817d1aa16283ce89cad936d0a48e2f35",
        config="a5c7533f3b72be6bb102b93e1b34ca3643af4e0590408a7881543cbb0aa80c4c",
        preprocessor=_DETR_PREPROCESSOR,
    ),
    _hf_onnx(
        "d-fine-s.onnx",
        "onnx-community/dfine_s_coco-ONNX",
        "a3cf03147a9b86c78475139115c8ac142577352d",
        model="cd8a49a945feda6d28c6304ae8ae85c2759ba1d78a5a83a22c5ce8db82ef7238",
        config="9338ef3863d6e95627d4ab06009fa85b1dd523b346b5c3595de2b08862136e99",
        preprocessor=_DETR_PREPROCESSOR,
    ),
    _hf_onnx(
        "d-fine-m.onnx",
        "onnx-community/dfine_m_coco-ONNX",
        "489756db2825cb068a588fe930af239a656d1fe1",
        model="70aaa837978a06ba44ad17398c7079ae5a1a7b1a9032b5d7053981e1ada02d6b",
        config="3f4b9b9a9e4468cb58c9cda85b29d6298e4ee4d809df8844f57d0663cfe88b4f",
        preprocessor=_DETR_PREPROCESSOR,
    ),
    _hf_onnx(
        "d-fine-l.onnx",
        "onnx-community/dfine_l_coco-ONNX",
        "e09b218185400510b68d067bbd0c9379d905ffcd",
        model="d678f3baebfb909d3a20f21d1d807544d0172ed47fa1ab88e7fcdec7e365b236",
        config="8f97a56bad02b865bbab33e181eea93ad336cf5cb88151acf930eccb4625330b",
        preprocessor=_DETR_PREPROCESSOR,
    ),
    _hf_onnx(
        "d-fine-x.onnx",
        "onnx-community/dfine_x_coco-ONNX",
        "b67b16d98f1f95e2af0b6d0b8f74ad956557fe8c",
        model="644fb5124c9c035a6082f23419da693c19ac857bd984ab7af5e353779368a03b",
        config="c3b580f1c68013a7c5737e0f2fdf6ddf3434cbb947b10d7388e0c5b652934317",
        preprocessor=_DETR_PREPROCESSOR,
    ),
]

# RF-DETR (Roboflow / LWDETR head, DINOv2 backbone) — Apache 2.0 up to Large.
# Heavier ViT backbone: cleaner false-positive profile but memory-bandwidth-
# bound, so it belongs on a DISCRETE GPU (Arc/dGPU), NOT a budget iGPU
# (measured ~3 fps + ~2 GB OOM on an N305 UHD vs ~24 fps on an Arc A380).
# install.sh's detect_gpu_tier picks it only for the dgpu-arc tier. I/O verified
# structurally against our validated 640 export: dynamic [B,3,H,W] input (set to
# 640, must be divisible by 32), outputs pred_boxes[.,300,4] then logits[.,300,91]
# — a positional drop-in for RFDetrPostprocessor. A model fine-tuned on a
# deployment's own footage is built by tools/detector_finetune, not fetched.
RFDETR_MODELS: list[ModelSpec] = [
    _single(
        "rf-detr-nano.onnx",
        "onnx-community/rfdetr_nano-ONNX",
        "eae21cee0687a91bcf9fa071605c48d7705d2d91",
        "onnx/model.onnx",
        "9cbac6b11ce34a03034e4d5a24cfac5f18632fd6761d1311dd640232088d7fee",
    ),
]

# Embedders — vision backbones for re-ID, all Apache 2.0
EMBEDDERS: list[ModelSpec] = [
    _hf_onnx(
        "dinov2-vits14.onnx",
        "onnx-community/dinov2-small",
        "8b1f705a3a7f6f062f6bdd21986c1583d3ef105d",
        model="f22797eabf810a75e41de68d378541ebea372122b25c4ce3ef25ff618250c20a",
        config="50965b6c1dc4a9e38af8b5e8736cf059e56aa60d9047c2aef05f7e134371d02a",
        preprocessor=_DINOV2_PREPROCESSOR,
    ),
    _hf_onnx(
        "dinov2-vitb14.onnx",
        "onnx-community/dinov2-base",
        "31ef06cac16d5d301c5930d147002a058c85a5e4",
        model="320d1012a6fc65b101fc85ca30ee7a47b2e4f6a2e8bd78fb9d7036def0e30cb0",
        config="8267f5fd4946c80f37cc7480a92a041fcf3ae27a5242aa2dd05f1ebb86fb03e9",
        preprocessor=_DINOV2_PREPROCESSOR,
    ),
]

# Appearance ReID — OSNet x0.25 (msmt17), MIT (KaiyangZhou/torchreid). Used by
# BOTH the tracker (inline appearance ReID) and the embedder (body backbone) —
# they share /models/osnet_x0_25_msmt17.onnx, so this is a hard requirement on
# the require-GPU nvidia/intel variants (both services refuse to start without
# it). ~0.9 MB, 512-d output (matches migration 040's vector(512)). No permissive
# ORG mirror exists; anriha's repo is the cleanest MIT-licensed ONNX export.
# Mirror into a Bacinac HF repo if upstream-deletion resilience is ever needed.
REID_MODELS: list[ModelSpec] = [
    _single(
        "osnet_x0_25_msmt17.onnx",
        "anriha/osnet_x0_25_msmt17",
        "1e22b925c70caa5591e9fab3f5540af8484bcad8",
        "osnet_x0_25_msmt17.onnx",
        "e78604f4ccda49b8f41cd0f8f7303800ce75d2361895ebb0729513c1bf53d277",
    ),
]

# Face stack — only commercially clean choice that ships with explicit
# Apache 2.0 / MIT weights (most InsightFace variants are research-only
# due to MS1M/Glint training data). See core/src/baba_core/face.py for
# the license audit notes. BYOM weights (SCRFD, TopoFR) are never fetched.
FACE_MODELS: list[ModelSpec] = [
    # YuNet — face detector (~1 MB, MIT). opencv_zoo's HF mirror.
    _single(
        "face_yunet.onnx",
        "opencv/face_detection_yunet",
        "3cc26e7f1014a5ee5d74a42acee58bafc9d0a310",
        "face_detection_yunet_2023mar.onnx",
        "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    ),
    # AuraFace v1 — ArcFace ResNet100 retrained on commercial-clean data
    # by fal (~261 MB, Apache 2.0). The only widely-distributed face
    # embedder with explicit Apache 2.0 on the weights.
    _single(
        "face_auraface.onnx",
        "fal/AuraFace-v1",
        "af6d057c9b0ec4071d4c49c80e3539258798b609",
        "glintr100.onnx",
        "a7933ea5330113b01c9b60351d8f4c33003f145d8470ac5f0e52ee2effe25c60",
    ),
]

ALL_MODELS: list[ModelSpec] = (
    SAM2_MODELS + DETECTORS + RFDETR_MODELS + EMBEDDERS + REID_MODELS + FACE_MODELS
)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _place(spec: ModelSpec, repo_file: str, dest: Path) -> bool:
    from huggingface_hub import hf_hub_download  # pyright: ignore[reportMissingImports] — installed by download_models.sh in its throwaway container
    from huggingface_hub.utils import (  # pyright: ignore[reportMissingImports] — installed by download_models.sh in its throwaway container
        EntryNotFoundError,
        RepositoryNotFoundError,
        RevisionNotFoundError,
    )

    want = spec.sha256[repo_file]
    if dest.exists():
        got = sha256_of(dest)
        if got == want:
            log.info("skip %s (present, sha256 verified)", dest.name)
            return True
        log.error(
            "%s is on disk but is not %s@%s:%s (sha256 %s, expected %s); move it aside and rerun",
            dest,
            spec.repo,
            spec.revision[:12],
            repo_file,
            got,
            want,
        )
        return False

    log.info("downloading %s from %s@%s:%s", dest.name, spec.repo, spec.revision[:12], repo_file)
    try:
        src = Path(hf_hub_download(repo_id=spec.repo, filename=repo_file, revision=spec.revision))
    except (EntryNotFoundError, RepositoryNotFoundError, RevisionNotFoundError) as exc:
        log.error("failed to download %s: %s", dest.name, exc)
        return False
    got = sha256_of(src)
    if got != want:
        log.error(
            "%s@%s:%s has sha256 %s, expected %s; refusing it",
            spec.repo,
            spec.revision[:12],
            repo_file,
            got,
            want,
        )
        return False
    # Through a temporary name: an interrupted copy must not leave a file
    # that the next run takes for an already present model.
    part = dest.with_name(dest.name + ".part")
    shutil.copyfile(src, part)
    part.replace(dest)
    log.info("wrote %s (%d MB)", dest, dest.stat().st_size // 1_000_000)
    return True


def fetch(target_dir: Path, spec: ModelSpec) -> bool:
    ok = _place(spec, spec.onnx_file, target_dir / spec.target_name)
    stem = Path(spec.target_name).stem
    for sidecar in spec.sidecars:
        ok = _place(spec, sidecar, target_dir / f"{stem}.{Path(sidecar).name}") and ok
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--models-dir",
        type=Path,
        default=Path("/models"),
        help="Target directory (default /models — intended as a volume mount)",
    )
    parser.add_argument(
        "--detectors-only",
        action="store_true",
        help="Fetch only detectors (skip embedders and face stack)",
    )
    parser.add_argument(
        "--embedders-only",
        action="store_true",
        help="Fetch only DINOv2 embedders (skip detectors and face stack)",
    )
    parser.add_argument(
        "--face-only",
        action="store_true",
        help="Fetch only the face stack (YuNet + AuraFace)",
    )
    parser.add_argument(
        "--no-face",
        action="store_true",
        help="Skip the face stack (face-aware re-ID will be disabled at runtime)",
    )
    parser.add_argument(
        "--sam2-only",
        action="store_true",
        help="Fetch only the SAM2 zone-refinement models",
    )
    parser.add_argument(
        "--no-sam2",
        action="store_true",
        help="Skip the SAM2 stack (zone suggestions will not be pixel-refined)",
    )
    parser.add_argument(
        "--minimal",
        action="store_true",
        help=(
            "Fetch only the BABA default set (RT-DETRv2-R18 detector, "
            "OSNet-x0.25 appearance ReID, DINOv2-S body embedder, full face "
            "stack). ~430 MB vs the full zoo's ~3 GB. install.sh uses this by default."
        ),
    )
    parser.add_argument(
        "--detector",
        default="rtdetrv2-r18",
        help=(
            "Which detector the --minimal set fetches (basename, no .onnx). "
            "install.sh passes the GPU-tier default here: rf-detr-nano (Arc), "
            "d-fine-s (iGPU/nvidia), rtdetrv2-r18 (cpu). Ignored for the full zoo."
        ),
    )
    parser.add_argument(
        "--bake-nv12",
        action="store_true",
        help=(
            "After download, bake a .nv12.onnx variant of every fetched "
            "detector (YUV->RGB + normalise + permute in-graph) via "
            "tools/bake_preproc.py. Pass on nvidia/intel installs whose "
            "decoder chain emits NV12; pointless on cpu (RGB decode). "
            "Needs the onnx package (download_models.sh installs it)."
        ),
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args.models_dir.mkdir(parents=True, exist_ok=True)

    # Selector logic. --minimal short-circuits with just the defaults
    # the BABA stack ships pointing at. Otherwise: any --x-only flag
    # picks exactly that bucket; without one we fetch every default
    # bucket unless --no-face explicitly excludes the face stack.
    specs: list[ModelSpec] = []
    if args.minimal:
        # The selected detector and the shared body/face/reid/sam defaults.
        want = f"{args.detector}.onnx"
        det = next((s for s in (DETECTORS + RFDETR_MODELS) if s.target_name == want), None)
        if det is None:
            parser.error(f"unknown detector {args.detector!r}; provide a supported zoo name")
        specs.append(det)
        specs.extend(s for s in EMBEDDERS if s.target_name == "dinov2-vits14.onnx")
        specs.extend(REID_MODELS)  # osnet — hard-required by tracker + embedder
        if not args.no_face:
            specs.extend(FACE_MODELS)
        if not args.no_sam2:
            specs.extend(SAM2_MODELS)
    else:
        only_flags = [
            args.detectors_only,
            args.embedders_only,
            args.face_only,
            args.sam2_only,
        ]
        explicit_only = any(only_flags)
        if args.detectors_only or not explicit_only:
            specs.extend(DETECTORS)
        if args.embedders_only or not explicit_only:
            specs.extend(EMBEDDERS)
            specs.extend(REID_MODELS)
        if args.face_only or (not explicit_only and not args.no_face):
            specs.extend(FACE_MODELS)
        if args.sam2_only or (not explicit_only and not args.no_sam2):
            specs.extend(SAM2_MODELS)

    failures = sum(0 if fetch(args.models_dir, s) else 1 for s in specs)

    if args.bake_nv12:
        bake_script = Path(__file__).with_name("bake_preproc.py")
        detector_names = sorted({s.target_name for s in DETECTORS})
        for name in detector_names:
            src = args.models_dir / name
            if not src.exists():
                continue
            dst = args.models_dir / f"{src.stem}.nv12.onnx"
            if dst.exists():
                log.info("skip bake %s (already present)", dst.name)
                continue
            log.info("baking %s -> %s (NV12 preproc in-graph)", name, dst.name)
            result = subprocess.run(
                [
                    sys.executable,
                    str(bake_script),
                    "--input",
                    str(src),
                    "--output",
                    str(dst),
                    "--input-format",
                    "nv12",
                ],
                check=False,
            )
            if result.returncode != 0:
                log.error("bake failed for %s", name)
                failures += 1

    if failures:
        log.error("%d model step(s) failed", failures)
        return 1
    log.info("all models present in %s", args.models_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
