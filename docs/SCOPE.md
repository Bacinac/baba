# BABA — scope

Progress and plans live on the plan board in Ponistra (Plan BABA); this file holds what is
deliberately not planned.

## Options

Not planned, possibly never needed; each enters the plan as a step only when its trigger occurs.

- **Open-vocabulary detection (OmDet-Turbo).** Licence Apache 2.0 (confirmed 2026-11-07).
  Trigger: a class our detectors miss on our cameras; then export and measure quality on them.
- **A local VLM describing events and searching by language**, outside the hot path of frames.
  Trigger: hardware with room for it; measure memory, latency and retention first.
- **Replacing the detector or the embedder.** Published leaderboards are no reason. Trigger:
  a candidate better on labelled frames of our cameras, with the loaded engine's tensor
  contract, model-space isolation and the licences of code and weights checked.
- **ONVIF PTZ and further operational views.** PTZ needs a control contract, permissions and
  a device check; the views need the counters and the AI cost chosen in the existing
  statistics. Trigger: a PTZ camera in use, or a question the statistics cannot answer.
- **A lite variant on the UHD 730.** The original go/no-go rested on DEIMv2 INT8, now
  non-commercial. Trigger: a commercially usable candidate small enough to test.
