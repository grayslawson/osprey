# Assist and Survey

**Osprey Assist** is an optional companion process shipped inside the same
container image and Python wheel. It runs off until enabled, listens on
`127.0.0.1:8090`, and keeps Osprey's core controller completely independent.

**Survey** is built into Assist: one click sweeps the camera's full pan/tilt
range, stitches a day or night panorama, labels regions, and proposes presets,
patrol routes, night glare-avoidance views, and Frigate zones.

## Autonomy ladder

Every capability (`quality`, `patrol`, `followup`, `presets`, `survey`) uses
one of five explicit autonomy levels:

| Level | Behaviour |
|---|---|
| `off` | Disabled; no checks or runs execute |
| `observe` | Logs what it would do; writes nothing to the camera |
| `suggest` | *(Default)* Probes a candidate fix, captures before/after frames, reverts, and waits for approval |
| `act` | Applies safe reversible ISP changes automatically, checks before/after, and reverts if worse |
| `auto` | Same as `act`, plus structural changes (night views / presets / patrol) inside strict budgets with undo |

Every applied fix is re-checked immediately, after 1 minute, and after 10
minutes. If the problem does not improve by at least 10%, or another metric
regresses by 10%, Assist reverts the lever and rests it for 24 hours. An
operator **Undo** rests it for 7 days.

## Local rules vs AI providers

With no provider configured, Assist uses **local image rules only** and sends
zero frames off your network. When you opt in to a provider:

- **`chat`** providers (OpenAI-compatible `/chat/completions`): recommended for
  `survey.label`, drawing whole-picture labelled polygons with fallback model
  chains.
- **`decisions`** providers (OpenRouter-style `/decisions`): return typed
  probabilities for `choice`, `noul`, and `score` questions (`quality.diagnose`,
  `quality.judge`, or tiled survey labels).

> [!NOTE]
> Frames leave your host only when **both** `allow_frames: true` is set on the
> provider **and** `send_frames: true` is set on the specific task.

## Picture quality & night glare

Assist builds per-preset, day/night baselines so a dark scene isn't falsely
flagged as underexposed.

| Symptom | First lever |
|---|---|
| Glare at night | Nearby view offset (<= 4% range) that cuts IR wall bounce by >= 50%, saved as `<Name>Night` |
| Glare by day | Lower `aeTargetPercent`, then `hdr` |
| Blur | Small zoom nudge (plus optional `touch_focus` if enabled in `levers`) |
| Too dark / too bright | `aeTargetPercent`, then `brightness` / `contrast` |
| Noise | Raise `denoise` |

Assist never writes `focusPosition`, `irLedLevel`, `irLedMode`, or `wdr`: the
G5 PTZ ignores them on the wire, and Osprey enforces the block on Assist's
token.

## Self-tuning presets

When `capabilities.presets.mode` is above `off`, Assist can propose capped
re-aims (always <= 3% pan/tilt range) for:

1. **Lasting glare**: after 20+ samples across 3+ days with 60% glare.
2. **Activity drift**: when 30+ moving Frigate `person` detections cluster more
   than 15% off-center.
3. **Compose probe**: optional weekly `presets.compose` framing review.
4. **Busy spots**: weekly Survey proposal (`Busy spot N`) where Frigate sees
   >= 10 events with no preset aimed there.

Every re-aim is always an approval card with before/after frames and a
sharpness check (rejecting any aim below 90% of prior sharpness), because raw
motor `focus` values on the G5 PTZ do not reliably match lens sharpness.

## Panorama Survey pipeline

```mermaid
flowchart LR
  sweep["1. Snake Sweep (24 wide cells on G5)"] --> stitch["2. Equirectangular Stitch + Seam Score"]
  stitch --> label["3. raptor-vision Label (16 classes)"]
  label --> zoom["4. Targeted Zoom-Ins (up to 8)"]
  zoom --> heat["5. Interest Score (Prior + Model + Frigate Heat)"]
  heat --> prop["6. Proposals: Presets, Patrol Route, Night Views, Frigate Zones"]
```

For a G5 PTZ (`350° × 100°` travel, `99.7° × 51.9°` wide FOV at 25% overlap),
the wide sweep visits **6 × 4 = 24 cells** in a snake order and stitches a
`450° × 152°` equirectangular mosaic. It yields immediately if Frigate starts
tracking or an operator touches the controls, resuming from the next cell once
free.

### Frigate zone sync

Survey supports three `survey.frigate.writer` modes:

- `off` *(default)*: no Frigate proposals emitted.
- `osprey`: accepting a proposal writes per-preset `rv_` zones to Frigate
  (with config backup, version check, lock guard, and read-back) and toggles
  only the active preset's zones on arrival.
- `kestrel`: Kestrel polls `GET /survey/frigate.json` using the read-only
  `listen.link_token_file` bearer token.

## Where you approve suggestions

- **Console**: `Assist` and `Survey` tabs with before/after diff, glare grid
  overlay, Apply / Reject with reason / Snooze 24 h / Undo.
- **Home Assistant**: MQTT discovery device with mode selects, pending counter,
  before/after images, Approve/Reject buttons, plus the phone notification
  blueprint (`homeassistant/blueprints/automation/osprey/assist_approve.yaml`).
- **ntfy**: optional push alerts (`attach_frames: true` opts in to images).

## Full references

- [Assist Guide (`docs/assist.md`)](../docs/assist.md)
- [Survey Guide (`docs/survey.md`)](../docs/survey.md)
