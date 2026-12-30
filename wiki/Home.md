# Osprey Wiki

Welcome to the Osprey operator and engineering wiki. Osprey lets you run a
UniFi G5 PTZ camera with [Frigate](https://frigate.video) autotracking and
standard ONVIF/RTSP tooling, without UniFi Protect controlling the camera.

> [!WARNING]
> Osprey replaces UniFi Protect as the camera's native controller. Adopting a
> camera removes it from Protect and requires a factory reset. You can return
> the camera to Protect at any time, or keep Protect recording through the
> optional media-only ONVIF persona on port `8001`.

## Start here

| Page | What it covers |
|---|---|
| [Architecture and Protocol](Architecture-and-Protocol.md) | The north/south seam, `pyunifiwire`, TLS WebSocket JSON envelopes, `extendedFlv`, HEVC codec id 8, and RTSP/ONVIF translation |
| [Frigate Autotracking Guide](Frigate-Autotracking-Guide.md) | Camera entry, track codecs, `home` preset, calibration, arbitration, manual hold, and sentry patrol caveats |
| [Assist and Survey](Assist-and-Survey.md) | Local rules vs AI providers, picture-quality levers, self-tuning presets, 360-degree panorama survey, Frigate zone sync, and approvals |
| [Security and Networking](Security-and-Networking.md) | Secure vs legacy mode, VLAN/firewall ports, Protect Guard, trust boundaries, auth, CSRF, and privacy zones |
| [Hardware and Firmware](Hardware-and-Firmware.md) | Supported G5 PTZ status, experimental models, `osprey probe`, firmware matrix, and measured focus notes |
| [Ecosystem](Ecosystem.md) | `pyunifiwire`, `raptor-vision`, `kestrel`, Home Assistant, NixOS, Proxmox, wheel, and CLI launchers |
| [Troubleshooting and Diagnostics](Troubleshooting-and-Diagnostics.md) | `osprey doctor`, `/healthz`, `/readyz`, `/metrics`, common failure modes, and recovery playbooks |

## How Osprey fits in your stack

```mermaid
flowchart LR
  cam["UniFi G5 PTZ"] -- "TLS WS :7442 / TCP :7550 / :7444" --> osprey["Osprey Controller"]
  osprey -- "RTSP :8554 (zero-transcode)" --> frigate["Frigate NVR"]
  frigate -- "ONVIF PTZ :8000" --> osprey
  osprey -. "Media-only ONVIF :8001" .-> protect["UniFi Protect"]
  osprey -. "Local API + Token" .-> assist["Osprey Assist & Survey"]
  assist -. "Zones / Heat" .-> kestrel["Kestrel (optional)"]
  osprey -. "MQTT" .-> ha["Home Assistant"]
```

## Quick links

- **Official Documentation**: browse the generated [Docs hub](../docs/index.html) for exhaustive reference guides synced directly from `docs/`.
- **Interactive Sandbox**: test PTZ click-to-center, lease arbitration, and privacy zones directly in your browser on the [Live Console Sandbox](../demo.html).
- **Changelog**: review every release milestone in the [Changelog](../changelog.html).
- **Source & Issues**: [github.com/grayslawson/osprey](https://github.com/grayslawson/osprey)
