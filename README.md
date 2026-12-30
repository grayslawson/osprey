<p align="center">
  <img src="assets/osprey-header.png" alt="An osprey in flight" width="900">
</p>

<h1 align="center">Osprey</h1>

<p align="center">
  Run a UniFi G5 PTZ camera with Frigate autotracking, standard ONVIF, and RTSP, without UniFi Protect controlling the camera.
</p>

<p align="center">
  <a href="https://github.com/grayslawson/osprey/releases"><img alt="Release" src="https://img.shields.io/github/v/release/grayslawson/osprey?include_prereleases&style=flat-square"></a>
  <a href="https://github.com/grayslawson/osprey/actions/workflows/test.yml"><img alt="Tests" src="https://img.shields.io/github/actions/workflow/status/grayslawson/osprey/test.yml?branch=main&label=tests&style=flat-square"></a>
  <img alt="Python 3.13" src="https://img.shields.io/badge/python-3.13-3776ab?style=flat-square">
  <img alt="Stage: beta" src="https://img.shields.io/badge/stage-beta-b7791f?style=flat-square">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-2f6f54?style=flat-square"></a>
  <a href="https://grayslawson.github.io/osprey/demo.html"><img alt="Live Console Demo" src="https://img.shields.io/badge/demo-live%20console-1d4ed8?style=flat-square"></a>
</p>

<p align="center">
  <a href="https://grayslawson.github.io/osprey/">Site</a> &middot;
  <a href="https://grayslawson.github.io/osprey/demo.html">Interactive Console Demo</a> &middot;
  <a href="docs/README.md">Docs</a> &middot;
  <a href="https://grayslawson.github.io/osprey/wiki/">Wiki</a> &middot;
  <a href="docs/installation.md">Install</a> &middot;
  <a href="docs/troubleshooting.md">Troubleshooting</a>
</p>

---

Frigate autotracking requires an ONVIF PTZ camera. UniFi PTZ cameras speak a private protocol to UniFi Protect instead. Osprey stands in as the controller: the camera connects to Osprey, and Osprey exposes its video over RTSP and its pan, tilt, and zoom over standard ONVIF. Frigate remains the detector, recorder, and autotracker. Osprey does not install, configure, or run Frigate.

> [!WARNING]
> Osprey replaces UniFi Protect as the camera's controller. Adopting a camera removes it from Protect and requires a factory reset. You can [return the camera to Protect](docs/uninstall.md) later, or keep Protect recording through the [media-only ONVIF device](docs/protect-dual-adoption.md). This is beta software, and camera firmware updates can break protocol compatibility. Keep Osprey's ports on a trusted LAN or VLAN and never expose them to the internet.

```mermaid
flowchart LR
  camera["UniFi G5 PTZ"] -- "UniFi protocol (7442, 7444, 7550)" --> osprey["Osprey"]
  osprey -- "RTSP video (8554)" --> frigate["Frigate NVR"]
  frigate -- "ONVIF PTZ (8000)" --> osprey
  osprey -. "media-only ONVIF (8001, optional)" .-> protect["UniFi Protect"]
  osprey -. "local API + token" .-> assist["Assist & Survey (optional)"]
  assist -. "zone sets & privacy offers" .-> kestrel["Kestrel (optional)"]
```

## Capabilities

| Area | What Osprey provides |
| --- | --- |
| **Video restreaming** | Zero-transcode RTSP restreams of the camera's three encoder tracks (H.264 or H.265 per track). A bounded current-GOP keyframe cache (120 frames, 8 MiB cap) lets late-joining RTSP clients decode immediately instead of waiting for the next IDR frame. |
| **ONVIF PTZ & events** | Standard ONVIF PTZ control, presets, and events for Frigate autotracking. |
| **Browser console** | Single-page operator UI served at `/` behind password auth and usable inside Home Assistant ingress. Try the [Interactive Live Console Demo](https://grayslawson.github.io/osprey/demo.html) with no install. |
| **Live video & diagnostics HUD** | Browser-side WebCodecs H.264 decoding over WebSocket (up to 8 viewers), with a shared FFmpeg 5 fps preview fallback for H.265 tracks and older browsers. Toggle the **Stats** panel on the Live tab for live FPS, bitrate (kbps), decoder queue depth, and dropped frames. |
| **Privacy zones** | Drag rectangles onto any saved preset on the **Live** tab. Osprey blacks them out of the console stream, snapshots, preset thumbnails, and every frame Assist reads. Camera, ONVIF, and RTSP streams stay untouched. Zones can also be offered to Frigate as approval-only masks. |
| **Backup & restore** | Export presets (with stored focus values), patrol routes, and Assist state as one JSON file from **Settings** (`GET /api/v1/backup`, `POST /api/v1/backup/restore`), with no passwords, tokens, or images. Restore validates the bundle first, saves a rollback copy under `backups/`, and reverts every step on failure. |
| **Sentry patrol** | Idle preset tour ([guide](docs/sentry.md)) with live countdown on **Overview** and **Live**. Steps aside automatically for Frigate autotracking, manual control, or Assist trials. |
| **Setup wizard & CLI** | Browser wizard finds and adopts the camera, writes the Frigate camera block, and verifies the stack. Includes `osprey doctor`, `osprey config validate`, `osprey cert show\|ensure`, `osprey probe`, and [`osprey protect-guard`](docs/protect-guard.md). |
| **Monitoring & MQTT** | `/healthz`, `/readyz`, `/metrics` ([monitoring guide](docs/ptz-health.md#health-endpoint)), redacted live **Logs** view, and optional [MQTT](docs/mqtt.md) commands and state. |
| **Multi-camera & Protect** | **Cameras** grid tile view and active-lease header pill when running multiple cameras. Optional [media-only ONVIF device](docs/protect-dual-adoption.md) so UniFi Protect can keep recording alongside Frigate. |

## Assist and Survey (optional)

[Assist](docs/assist.md) runs as an optional second process in the same container image and wheel. It stays off until enabled, and Osprey does not depend on it. By default it uses local rules only and never sends frames to a model unless you configure a provider and allow frames for that task.

- **Picture quality:** tracks per-view sharpness, glare, exposure, and noise. Proposes setting changes, zoom nudges, or alternate night views when IR bounces off nearby walls. Compares before and after frames and reverts anything that does not help.
- **Smart patrol & follow-up:** shifts dwell time toward patrol points where Frigate sees people and vehicles, and can zoom in on small, still subjects that Frigate is not tracking. Always yields to Frigate and manual control.
- **Self-tuning presets:** proposes bounded re-aims (at most 3%) for persistent glare, off-center detections, or framing issues. Every re-aim requires approval.
- **Insights tab:** read-only charts of per-preset sharpness and glare, patrol visits and dwell time, model calls and cost, and decision outcomes over a day, week, or month.
- **Approvals:** handle cards from the console **Assist** tab, Home Assistant entities and the approval blueprint, or ntfy.
- **Survey ([guide](docs/survey.md)):** sweeps the camera's full range to stitch day and night panoramas in the **Survey** tab, with **1x to 5x zoom**, drag-to-pan, and toggleable overlays for **Regions**, **Presets**, **Patrol path**, and **Changes**. Proposes presets, a patrol route, night views, and per-preset Frigate zones. Every proposal can be reviewed and undone.

Enable Assist with `docker compose --profile assist` (using `compose.release.yaml`), the `assist: true` option in the Home Assistant app, or `services.osprey.assist.enable = true` on NixOS.

## Quick start

1. Start Osprey on a Linux host with a fixed LAN address:

   ```sh
   mkdir osprey && cd osprey
   curl -fsSLo compose.yaml https://github.com/grayslawson/osprey/releases/download/v0.9.0b9/compose.release.yaml
   docker compose up -d --wait && docker compose logs osprey
   ```

2. Open the setup link printed in the log (for example `http://192.0.2.10:8000/setup?token=...`). Links expire after one hour; run `docker compose logs osprey` to print a new one.

3. Follow the wizard. It confirms the host address, scans for the camera, adopts it, generates a Frigate camera block with addresses and passwords filled in, and runs end-to-end checks across the camera, video, ONVIF, and Frigate.

To enable optional Assist with the release Compose file:

```sh
docker compose --profile assist up -d
```

For bridge networking, manual setup, or troubleshooting, see [installation](docs/installation.md), [Frigate integration](docs/frigate-integration.md), and [troubleshooting](docs/troubleshooting.md).

## Requirements and ports

- Linux host with Docker Compose and a static LAN IP reachable by both the camera and Frigate. The container requires host networking, so Docker Desktop on macOS and Windows will not work.
- A UniFi PTZ camera not currently managed by UniFi Protect (the setup wizard walks through removing and resetting it if Protect still holds it).

| Port | Protocol | Purpose |
| --- | --- | --- |
| `7442`, `7444`, `7550` | TCP | Camera control, snapshots, and video push |
| `8000` | TCP | ONVIF, browser console, `/healthz`, `/metrics` |
| `8001` | TCP | Optional media-only ONVIF persona for UniFi Protect |
| `8554` | TCP | RTSP restream |
| `3702` | UDP | WS-Discovery |
| `10001` | UDP | Setup wizard camera discovery |

## Supported hardware and firmware

| Camera | Status | Notes |
| --- | --- | --- |
| UniFi G5 PTZ | Supported | Tested daily on firmware `5.5.13.67`; protocol notes in `pyunifiwire/SPEC.md` measured on `5.3.95`. |
| Other UniFi PTZ models | Experimental | Adoption, streaming, and reported PTZ ranges work. See [camera models](docs/camera-models.md) and `osprey probe`. |

Other firmware versions may work, but Osprey logs a warning and flags the **Health** tab because firmware updates can alter the private protocol. Re-test autotracking after any camera firmware update.

Osprey ships as a `linux/amd64` and `linux/arm64` container, a Home Assistant app (`amd64` and `aarch64`), a NixOS flake module, and a Python 3.13 wheel. Check Frigate's [autotracking requirements](https://docs.frigate.video/configuration/autotracking) for your existing Frigate instance.

## Other install methods

| Target | How to install |
| --- | --- |
| **Home Assistant app** | Add `https://github.com/grayslawson/osprey-ha-apps` under **Settings > Apps > App store > Repositories**. |
| **NixOS** | Use the flake package and `nixosModules.default`. See [NixOS](docs/nixos.md). |
| **Proxmox VE** | Docker or Podman guest installer under `packaging/proxmox/`. |
| **Python wheel** | Attached to each GitHub release (`osprey-ptz`, requires Python 3.13). |
| **CLI launchers** | [Homebrew](https://github.com/grayslawson/homebrew-osprey), [Chocolatey](https://github.com/grayslawson/chocolatey-packages), and npm ship `osprey doctor` and Compose helpers only, not the controller. |

<details>
<summary>CLI commands and diagnostics reference</summary>

`osprey` dispatches all subcommands from one entrypoint (with no command, it runs the controller):

| Command | Description |
| --- | --- |
| `osprey run` | Run the controller (default) |
| `osprey setup` | Run the controller with the browser setup wizard open |
| `osprey doctor` | Read-only deployment checks (`--host`, `--camera`, `--callback`, `--frigate`, `--config`, `--ports`) |
| `osprey healthcheck` | Exit 0 when `/healthz` responds |
| `osprey config validate` | Validate `osprey.json` without starting services |
| `osprey manage` / `adopt` | Point a camera at this Osprey instance |
| `osprey custody` | Move a camera between controllers |
| `osprey cert show\|ensure` | Inspect or create the control TLS certificate |
| `osprey probe` | Collect a diagnostic bundle for an unsupported camera model |
| `osprey protect-guard` | Check or create the UniFi firewall rule blocking Protect adoption |
| `osprey assist` | Manage the optional Assist process |
| `osprey version` | Print the installed Osprey version |

Example diagnostics run:

```sh
osprey doctor --host 192.0.2.10 --camera 192.0.2.50 --frigate http://192.0.2.20:5000
```

Backup and restore endpoints (also wired to **Settings** in the console):

```sh
curl -fsSL -o osprey-backup.json http://192.0.2.10:8000/api/v1/backup
```

</details>

<details>
<summary>UniFi Protect coexistence</summary>

Protect and Osprey cannot both control the same camera. To keep Protect recording, enable the [media-only ONVIF device](docs/protect-dual-adoption.md) and block Protect from adopting the physical camera with [Protect guard](docs/protect-guard.md). To return the camera to Protect completely, follow [uninstall and return to Protect](docs/uninstall.md).

</details>

## Osprey ecosystem

| Repository | Role |
| --- | --- |
| [`osprey`](https://github.com/grayslawson/osprey) | PTZ controller, RTSP/ONVIF server, browser console, and optional Assist/Survey process |
| [`pyunifiwire`](pyunifiwire/README.md) | Zero-dependency UniFi camera wire-protocol library bundled in `pyunifiwire/` |
| [`raptor-vision`](https://github.com/grayslawson/raptor-vision) | Scene-understanding library and guarded Frigate config writer shared by Osprey and Kestrel |
| [`kestrel`](https://github.com/grayslawson/kestrel) | AI auto-configuration sidecar for Frigate zones, masks, profiles, and event analysis |
| [`osprey-ha-apps`](https://github.com/grayslawson/osprey-ha-apps) | Home Assistant app repository for Osprey |
| [`homebrew-osprey`](https://github.com/grayslawson/homebrew-osprey) | Homebrew tap for the `osprey` diagnostics CLI |
| [`chocolatey-packages`](https://github.com/grayslawson/chocolatey-packages) | Chocolatey packages for the Windows Compose/diagnostics launcher |

## Documentation

- **Site:** [grayslawson.github.io/osprey](https://grayslawson.github.io/osprey/)
- **Interactive demo:** [Live Console Sandbox](https://grayslawson.github.io/osprey/demo.html)
- **Wiki:** [wiki/Home.md](wiki/Home.md) (hosted at [grayslawson.github.io/osprey/wiki/](https://grayslawson.github.io/osprey/wiki/))
- **Reference docs:** [docs/README.md](docs/README.md) ([configuration](docs/configuration.md), [API](docs/api.md), [operator UI](docs/operator-ui.md), [upgrading](docs/upgrading.md), [FAQ](docs/faq.md), [security](docs/security.md))
- **Vulnerability reporting:** [`SECURITY.md`](SECURITY.md)

## Origins

Osprey carries forward and renames [Cuckoo](https://github.com/rjmotion/cuckoo) and bundles [pyunifiwire](https://github.com/rjmotion/pyunifiwire) under `pyunifiwire/`. Pre-rename filenames such as `cuckoo.json` and `cuckoo.pem` remain readable as fallbacks; see [upgrading](docs/upgrading.md).

## Contributing and license

Read [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`AGENTS.md`](AGENTS.md), and run `make check` before opening a pull request. Remove credentials, private IP addresses, MAC addresses, and recordings from bug reports.

Licensed under MIT. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE). Osprey is an independent project and is not affiliated with, endorsed by, or supported by Ubiquiti Inc. UniFi and UniFi Protect are trademarks of Ubiquiti Inc., used here only to identify compatible hardware.
