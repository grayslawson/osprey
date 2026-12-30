# Ecosystem

Osprey is designed as one clean, focused piece of a modular open-source stack
for self-hosted UniFi PTZ cameras and Frigate NVR.

## Core & companion projects

### [`pyunifiwire`](https://github.com/rjmotion/pyunifiwire)

The shared UniFi camera wire-protocol library bundled directly under
`pyunifiwire/`. Zero heavy dependencies; implements:

- UDP `10001` TLV discovery encoding/decoding
- WebSocket `secure_transfer` and `ptz1` framing & JSON envelopes
- `extendedFlv` demuxing (20-byte trailer, HEVC codec id `8`, H.264 id `7`)
- Annex-B NAL parameter-set extraction and stream state helpers

### [`raptor-vision`](https://github.com/grayslawson/raptor-vision)

The shared MIT-licensed scene-understanding library vendored cleanly under
`src/osprey/third_party/raptor_vision/` (stdlib + Pillow only, zero runtime
network fetches). Powers:

- Unified 16-class outdoor vocabulary (`door`, `gate`, `driveway`, `path`,
  `street`, `sidewalk`, `yard`, `porch`, `fence_line`, `sky`, `wall_eaves`,
  `foliage`, `glare_source`, `timestamp`, `neighbour`, `other`)
- Whole-picture polygon labelling (chat vision models with fallback chains) and
  tile labelling (decisions models)
- Local rules floor (sky, foliage, glare)
- Interest scoring (`0.45 * prior + 0.25 * model + 0.30 * heat`)
- Shared `frigate.Writer` with backup, version check, lock guard, and read-back

### Kestrel

Companion sidecar for Frigate zone management across any camera. When paired
with Osprey:

- Reads per-preset zone proposals from `GET /survey/frigate.json` using the
  read-only `listen.link_token_file` token.
- Receives preset arrival/change events via `GET /arrival` or MQTT
  `preset_arrival`.
- Feeds event heat back into Survey (`survey.frigate.heat_from: kestrel`).
- Accepts privacy mask offers (`survey.frigate.offer_url`) for Frigate sync.

### Osprey Assist & Survey

Built directly into the same container image and wheel as an optional second
process (`docker compose --profile assist`). Never required for core PTZ or
RTSP operation; ships local rules by default and supports optional chat or
decisions AI providers.

## Integration & distribution targets

| Target | Repo / Location | Highlights |
|---|---|---|
| **Home Assistant Add-on** | `grayslawson/osprey-ha-apps` | Native ingress, MQTT discovery, optional Assist toggle, phone approval blueprint |
| **NixOS Flake** | `flake.nix` (`nixosModules.default`) | Hardened `DynamicUser` systemd units (score `1.2`), `LoadCredential` secrets, VM test |
| **Proxmox VE** | `packaging/proxmox/` & `scripts/proxmox-install.sh` | Docker/Podman guest installer + pending native Debian 13 LXC scripts |
| **Container Image** | `ghcr.io/grayslawson/osprey` | `linux/amd64` + `linux/arm64`, keyless cosign signed |
| **Python Wheel** | GitHub Release (`osprey-ptz`) | Python 3.13 wheel with optional `[assist]` and `[validate]` extras |
| **CLI Launchers** | Homebrew, Chocolatey, npm | `osprey doctor` diagnostics and release Compose bootstrap |

## Architecture relationship

```mermaid
flowchart TB
  wire["pyunifiwire (Wire Protocol)"] --> osprey["Osprey Controller"]
  rv["raptor-vision (Scene Layer)"] --> assist["Osprey Assist & Survey"]
  rv --> kestrel["Kestrel (Zone Sidecar)"]
  osprey <--> assist
  assist <--> kestrel
  osprey --> frigate["Frigate NVR"]
  osprey --> protect["UniFi Protect (Media-only)"]
  osprey --> ha["Home Assistant & MQTT"]
```

## Attribution

Osprey is an independent open-source project licensed under MIT. See
[`NOTICE`](../docs/README.md) for upstream attribution. UniFi and UniFi Protect
are trademarks of Ubiquiti Inc.
