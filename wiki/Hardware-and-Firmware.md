# Hardware and Firmware

## Supported camera matrix

| Model | System ID | Status | Notes |
|---|---|---|---|
| **UniFi G5 PTZ** (`UVC G5 PTZ`) | `0xa59b` | **Supported** | End-to-end verified: adoption, H.264/H.265 RTSP, ONVIF PTZ, FOV-relative moves, click-to-center, presets, Frigate autotracking, Assist, Survey |
| Other UniFi PTZ models | Reported at adoption | Experimental | Adopt and stream over the shared wire protocol; PTZ uses reported ranges; FOV-relative moves & click-to-center are disabled until lens geometry is measured |
| Non-PTZ UniFi cameras | — | Out of scope | May stream, but Osprey exists specifically for PTZ cameras |

## G5 PTZ optical & mechanical measurements

| Property | Measured Value |
|---|---|
| Mechanical pan travel | `350°` |
| Mechanical tilt travel | `100°` |
| Wide FOV (zoom `0.0`) | `99.7° H × 51.9° V` |
| Encoder tracks | `video1` (`2688×1512`), `video2` (`1280×720`), `video3` (`640×360`) |
| Supported native codecs | `h264`, `h265`, `mjpg` |
| Audio | AAC-LC, 16 kHz |

## Firmware compatibility

| Firmware | Status | Details |
|---|---|---|
| `5.5.13.67` | **Tested (daily use)** | Primary production reference firmware |
| `5.3.95` | **Tested (protocol baseline)** | Wire captures documented in `pyunifiwire/SPEC.md` |
| Other versions | Untested | Osprey logs a warning and flags the Health tab; re-verify adoption, PTZ, and Frigate tracking after any update |

### Measured G5 PTZ focus behavior (2026-11-30)

Hardware testing uncovered important quirks operators should know:

- Preset recall (`go`) does **not** apply the stored focus value.
- ISP `focusPosition`, `irLedLevel`, `irLedMode`, and `wdr` commands are
  accepted on the wire and ignored by the camera.
- Raw reported `focus` numbers do not reliably match visual sharpness (observed
  soft at `223` and razor sharp at `223` after reboot).
- Because of this, Osprey Assist validates every preset re-aim and zoom probe
  using **before/after image sharpness**, never raw focus values.

## Adding a new model with `osprey probe`

`osprey probe` is strictly read-only. It sends a single UDP `10001` discovery
probe and parses a message dump, outputting a **redacted** JSON bundle safe to
attach to a GitHub issue.

1. Run Osprey with `--dump /tmp/osprey-messages.jsonl` and move the camera a
   little in the console so `EventMotorState` samples are recorded.
2. Generate the redacted bundle:

```sh
osprey probe --camera 192.0.2.20 --dump /tmp/osprey-messages.jsonl --out probe.json
```

3. Review `probe.json` and attach it to a **Camera model support** issue.
4. Delete the raw `/tmp/osprey-messages.jsonl` dump (it is **not** redacted).

## Platform support

| Distribution | Architectures | Runs Controller |
|---|---|---|
| Docker / Podman container | `linux/amd64`, `linux/arm64` | Yes |
| Home Assistant app | `amd64`, `aarch64` | Yes (with ingress + optional Assist) |
| NixOS flake & module | `x86_64-linux`, `aarch64-linux` | Yes (`DynamicUser` + `LoadCredential`) |
| Proxmox VE LXC | `amd64` | Pending hardware test (Docker/Podman installer ready) |
| Python wheel (`osprey-ptz`) | Python 3.13 | Yes |
| Homebrew / Chocolatey / npm | macOS / Windows / Linux | Diagnostics & Compose launchers only |

> [!WARNING]
> Docker Desktop on macOS and Windows cannot expose host networking to a LAN
> camera. Run Osprey on a Linux host with a static LAN IP.

## Full reference

- [Camera Models (`docs/camera-models.md`)](../docs/camera-models.md)
- [Installation (`docs/installation.md`)](../docs/installation.md)
