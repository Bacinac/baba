# BABA — Architecture

BABA is a set of small services around a message bus. Each camera is decoded
once; the decoded frames sit in shared memory, and every stage that needs a
frame reads it from there, while the bus carries only small messages about
what was seen. Postgres with pgvector keeps everything that must outlive a
restart: cameras, tracks, events, identities, recordings and settings.

## Principles

- **Decode once, read many.** One process decodes a camera, on the GPU where
  there is one, into a shared-memory ring. Bus messages carry a frame's
  sequence number, not its pixels: a full-resolution frame is several
  megabytes, and copying it to every subscriber would cost more than the
  inference.
- **The whole frame, every time.** Detection runs on full frames at a steady
  rate instead of behind a motion trigger, so a person standing still is not
  lost. A quiet scene lowers the frame rate; it never switches detection off.
- **Names require face evidence.** Face embeddings identify people only within
  the model space that produced them. Body embeddings group anonymous tracks
  within bounded camera and time scopes, and can continue a recent face anchor
  when configured; they do not independently assign a person's name.
- **Independent stages.** Each service subscribes to what it needs, so a slow
  stage falls behind on its own without stalling the others.
- **Resource ownership spans cancellation.** Native work retains its lock until
  completion and has a finite restart deadline (`baba_core.native`). A service
  owns its background tasks (`baba_core.task_owner`) and closes them before
  pools or frame readers. File/metadata deletion completes its batch before
  reporting cancellation; track finalization retains retry ownership until commit.
- **Hardware behind plug-in backends.** Inference and decoding are backends
  found by Python entry point. ONNX is the one model format; each backend
  compiles it for its hardware on first load and caches the result.
- **Permissive models by default.** Everything BABA downloads may be used
  commercially; models under other licenses are the operator's to bring (see
  [LICENSES.md](LICENSES.md)).

## Components

| Component         | Role                                                                                                                                                                                                                                       |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `ingestor`        | One decoder per enabled camera; writes frames to the shared-memory ring and adapts the frame rate to scene activity                                                                                                                        |
| `detector`        | Batched transformer detection (RT-DETRv2, D-FINE, RF-DETR) on the GPU; very wide frames are split into overlapping tiles                                                                                                                   |
| `tracker`         | Per-camera tracking (Norfair with OSNet appearance); motion state (moving, stationary, parked) and the activity verdict the ingestor follows                                                                                               |
| `embedder`        | Body embeddings (OSNet) and faces (YuNet, AuraFace, or selected BYOM models) for tracked objects, sampled from the ring and native recordings                                                                                              |
| `event-manager`   | Turns track lifecycles into durable tracks and events, zone entries, exits and dwell; thumbnails                                                                                                                                           |
| `state-evaluator` | DINOv2 scene states of fixed regions (a gate open, a garage door up), learnt from reference crops; swaps a camera to its plate profile while a headlight drowns the plate zone                                                             |
| `plate-reader`    | License plates read off native recorded segments minutes after the fact, on the CPU (BYOM models, off until named); the state-evaluator's image in a process of its own, so a read that outlives its deadline cannot stop scene evaluation |
| `recorder`        | Continuous recording per camera without transcoding, in segments, with tiered retention                                                                                                                                                    |
| `doorbell`        | Button presses from supported doorbells, as events                                                                                                                                                                                         |
| `hwstats`         | CPU, memory and GPU gauges for the System page                                                                                                                                                                                             |
| `api`             | REST and live updates (server-sent events), authentication, notification rules, zone drawing with SAM2, the AI assistant, database migrations                                                                                              |
| `web`             | SvelteKit interface; proxies the API and the live-view streams                                                                                                                                                                             |
| `nats`            | Message bus                                                                                                                                                                                                                                |
| `postgres`        | Postgres 19 with pgvector                                                                                                                                                                                                                  |
| `go2rtc`          | Live view over WebRTC and snapshots                                                                                                                                                                                                        |

## Data flow

```mermaid
flowchart LR
  cam[Cameras] --> ing[ingestor]
  ing -- frames --> ring[(shared-memory ring)]
  ing -- frame refs --> det[detector]
  det -- detections --> trk[tracker]
  trk -- tracks --> emb[embedder]
  trk -- tracks --> evm[event-manager]
  trk -. activity .-> ing
  ring --> det & trk & emb & evm & st[state-evaluator]
  emb --> pg[(Postgres + pgvector)]
  evm --> pg
  st --> pg
  media --> pr[plate-reader] --> pg
  cam --> rec[recorder] --> media[(media disk)]
  pg -- new events --> api[api] --> web[web]
  cam --> g2r[go2rtc] --> web
```

A frame's path: the ingestor decodes it into the ring and publishes a
reference on `baba.frames.<camera>`. The detector reads the frame, runs the
model and publishes boxes; the tracker links boxes into tracks and publishes
them on `baba.tracks.<camera>`. The embedder and the event-manager both follow
the tracks: the embedder stores embedding samples, and when a track ends the
event-manager keeps its best sample, writes the track and its events, and
evaluates the zones it crossed. Postgres `NOTIFY` tells the API about new
events, and the API pushes them to the browser and runs the notification rules.

Recording is a separate path straight from the camera, so a slow detector can
never cost footage.

## Storage

| Store                          | Holds                                                                                                                                              |
| ------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| Postgres (`/state`, fast disk) | Cameras, zones and rules; tracks, events and their embeddings (HNSW indexes); identities and reference photos; recording index; users and settings |
| Models (`/models`, fast disk)  | ONNX models and the compiled engine caches                                                                                                         |
| Media (`/media`, slow disk)    | Recordings, event clips and thumbnails                                                                                                             |
| Shared memory                  | The frame ring; nothing there survives a restart                                                                                                   |

Schema changes are numbered SQL files in `db/migrations`, applied in order by
the API at start and recorded in `schema_versions`.

## Interfaces

- **HTTP API** at `:8080`. Its OpenAPI schema is not served (no `/docs`,
  `/redoc` or `/openapi.json`); the web interface's types are written by hand.
  Live updates arrive as server-sent events. From outside, everything goes
  through the web server on `:5173`: it authorizes live media, forwards
  `/api`, and sets the security headers on every response (a page's CSP comes
  from SvelteKit). Routes that run a model, call a billed provider or
  re-encode video carry a per-account budget (`baba_api/rate_limit.py`).
- **Message bus** subjects under `baba.*`. The bus stays on the host unless
  its client or WebSocket port is published for a named peer.
- **DIDA** mirrors BABA's per-camera state (occupied zones, what is in view,
  scene states) and its camera roster from `baba.state.*` and `baba.roster`,
  and switches camera lights through BABA's API, authenticated as a peer. It
  also mirrors `baba.health`, the host's watchdog and backup snapshot. BABA
  decides what is true; DIDA derives nothing of its own.
  - `baba.state.<camera uuid>` is a full snapshot, published on change and
    repeated every minute. `online` says whether analysed frames still arrive:
    after five minutes without one it turns `false`, every vision field
    (`motion`, `person_count`, `object_class`, `zones`, `identities` and their
    companions, `lens_obstructed`) falls to empty and `light_condition` leaves
    the body. `since` is when the current `online` value began: the first
    frame back, or the last frame before the silence (`null` when none was
    seen). Until the event-manager knows, for at most five minutes after it
    starts, `online` is absent and the mirror keeps what it had. DIDA turns
    `online` into the reachability of that one camera's device: `false` takes
    it down, and only `true` brings it back. A snapshot without `online`
    leaves a camera last called offline down and any other camera up. When
    the whole install falls silent for 150 s, DIDA takes all its cameras down
    itself, and the first snapshot afterwards restores each one by this rule.
  - `baba.health` carries `cameras`, each enabled camera with `online` and
    `since` on the same clock; a camera without a picture makes `ok` false.
    The changes themselves are `camera_offline` and `camera_online` in
    Activity and on `baba.events.<camera uuid>`.
  - `moved` on `baba.state.<camera uuid>` says the camera no longer looks
    where it has looked before, and `moved_since` since when; both are absent
    until the tracker has a verdict, and both hold through an offline spell.
    `baba.health` carries the same pair per camera, and a moved camera makes
    `ok` false. The changes are `camera_moved` and `camera_returned` in
    Activity. The tracker decides it on the CPU from one small luma picture
    every ten seconds, compared cell by cell with the views that camera has
    learned (`camera_view_refs`): for a day from its first reference a camera
    learns every look that holds, after that a view that agrees with none of
    them for ten minutes is a moved camera. A move BABA ordered itself
    (`cameras.ptz_away_since`) is never judged, and a newly saved home
    (`cameras.ptz_home_set_at`) starts the learning again.
- **Camera motors (PTZ).** An administrator turns a camera from its live
  view; the API (`baba_api/camera_ptz.py`, routes under `/cameras/{id}/ptz`)
  is the only thing that orders a motor. What a camera can do (pan and tilt,
  zoom, presets, auto-tracking of its own) is read off the device, and a
  camera without a motor answers 404, apart from one that did not answer
  (502). A camera has one **home** position, the one its zones and regions are
  drawn for: saving it writes a preset and the guard position on the device
  and `cameras.ptz_home_preset` / `ptz_home_set_at` here. A move ordered from
  BABA sets `cameras.ptz_away_since` before the motor turns, and it returns to
  NULL only when the camera is back on home and has stopped; the device's
  guard returns the camera 60 s after the last command and the API sends its
  own return 15 s behind it. A camera that comes back from an outage
  (`camera_online`), and every camera when the API starts, is sent home unless
  `ptz_away_since` is set. The tracker reads `ptz_away_since` (the view is
  away on purpose, do not judge it) and `ptz_home_set_at` (a view reference
  older than this describes another position).
- **Identities** can be seeded from photo libraries (OPUS, Immich) as
  reference photos.
- **Notifications** go out by e-mail, Slack, Telegram or webhook.

## Security

Users sign in with a password (Argon2) and an optional second factor with
recovery codes; the session is an HttpOnly cookie, marked Secure when BABA
runs behind TLS. The bus has its own accounts with generated credentials.
BABA serves plain HTTP and expects TLS from a tunnel or reverse proxy in front
of it; video leaves the host only through a channel the operator connects.

## Deployment

Everything runs in containers from one `docker-compose.yml`, with an override
per hardware variant:

| Variant  | Detector     | Other models        | Decode                          | Frame ring |
| -------- | ------------ | ------------------- | ------------------------------- | ---------- |
| `nvidia` | TensorRT     | ONNX Runtime (CUDA) | NVDEC                           | NV12       |
| `intel`  | OpenVINO     | OpenVINO            | VAAPI, or Quick Sync on an iGPU | NV12       |
| `cpu`    | ONNX Runtime | ONNX Runtime        | software                        | RGB        |

Each service runs exactly one backend per job, derived from its variant, and
refuses to start when that backend is unavailable; nothing falls back to the
CPU. The only per-host choice is the decoder (`BABA_DECODER_BACKEND`), for an
Intel iGPU that needs Quick Sync. `install.sh` picks the variant, lays out the
storage tiers and writes `.env`; `install.sh --upgrade` pulls or builds new
images and restarts. Images are published per variant to
`ghcr.io/bacinac/baba`.

Two safety nets run on the host, outside every container, as systemd timers
that both `install.sh` and `deploy/remote.sh` install from
`scripts/lib/hostunits.sh`: the watchdog (`scripts/heal-unhealthy.sh`, every
minute) restarts unhealthy containers up to three times in 30 minutes, and the
backup (`scripts/backup.sh`, `BABA_BACKUP_SCHEDULE`, daily by default, `off`
removes it) keeps the last `BABA_BACKUP_KEEP` archives. Root runs copies of
both scripts from `/usr/local/lib/baba`, never the checkout. Each run writes a
JSON report into the api's state directory; `GET /system/health` and
`baba.health` say what the reports mean, and a missing or stale report is
shown as a fault, never as fine. Beside them stands each camera that sends no
picture, with since when, and whether the floodlights' device timers follow the
night: a floodlight's timer is set to sunset–sunrise at the site (Settings →
System → Location, `app_settings['site']`), and until that position is entered
it stays open across the day and the report says so.

## Extending

- **A detector model:** put an ONNX file into `BABA_MODELS_HOST` and select it
  in Settings; the backend compiles it on first load.
- **An inference backend or decoder:** a package in `backends/` that
  implements the protocol in `core/src/baba_core/backend.py` and registers an
  entry point under `baba.backends` or `baba.decoders`.
- **Another maker's camera motor:** a class with the `PtzAdapter` protocol in
  `services/api/src/baba_api/camera_ptz.py`, added to `ADAPTERS`; `Ptz` (home,
  away, the return) stays as it is.
- **A notification channel:** a sender in
  `services/api/src/baba_api/notifications.py` and its settings form in the
  web interface.

## Repository layout

```text
backends/     inference backends and video decoders, one package each
core/         baba_core: frame ring, wire types, model helpers, shared logic
services/     one directory per service listed above
web/          SvelteKit interface
db/           SQL migrations
docker/       base images per hardware variant
deploy/       deployment to own instances, TLS front ends, release publishing
tools/        model download and conversion
scripts/      backup and maintenance
tests/        test suite
install.sh    installer and upgrader
```
