# Security and Networking

Osprey is designed for a **trusted LAN or dedicated camera VLAN**. Never
forward any Osprey port to the public Internet.

## Ports and trust boundaries

| Port | Proto | Peer | Trust Boundary & Exposure |
|---|---|---|---|
| `7442` | TCP | Camera | TLS WebSocket control & PTZ channel. Restrict to the camera's static IP. |
| `7444` | TCP | Camera | One-time HTTPS snapshot uploads. Camera-only in secure mode. |
| `7550` | TCP | Camera | Raw `extendedFlv` media ingest. Camera-only in secure mode. |
| `8000` | TCP | Clients | ONVIF SOAP (WS-Security), operator console (session + CSRF), `/healthz`, `/readyz`, `/metrics`. |
| `8001` | TCP | Protect / NVR | Optional media-only ONVIF persona (zero PTZ capability). |
| `8554` | TCP | Frigate / NVR | RTSP video (Digest auth in secure mode; video payload is unencrypted). |
| `3702` | UDP | LAN clients | WS-Discovery multicast (does not cross Docker bridge or routed subnets). |
| `10001` | UDP | Setup wizard | UniFi camera discovery broadcast (direct probe works across bridges). |
| `8090` | TCP | Localhost only | Osprey Assist API (`127.0.0.1:8090`), protected by bearer token. |

## Secure mode vs legacy mode

On first boot with an empty state volume, Osprey selects **secure mode** and
persists it to `security-mode`:

| Control | Secure Mode (new installs) | Legacy Mode (upgraded pre-secure installs) |
|---|---|---|
| ONVIF | WS-Security `PasswordDigest` required (`frigate` user) | Anonymous unless configured |
| RTSP | Digest auth required (`osprey` user) | Anonymous unless configured |
| Media `7550` & Snapshot `7444` | Only the adopted camera IP is accepted | Any peer unless `cameras[].ip` is set |
| Console & `/api/v1` | Locked (`503`) until admin password is configured | Same |

> [!TIP]
> Reserve the camera's IP in DHCP and set `cameras[].ip` (or
> `--expected-camera-ip`) explicitly. Learned IPs live in memory and reset on
> restart, whereas a configured IP locks down `7444`/`7550` immediately from
> boot.

## UniFi Protect Guard

If a UniFi Protect console shares reachability with your adopted camera,
Protect still displays an **Adopt** button, and one accidental click steals the
camera back from Osprey.

`osprey protect-guard` audits (or creates) the UniFi Network firewall rule
blocking the Protect console from reaching the camera's management plane while
leaving Protect able to record Osprey's media-only ONVIF persona on port `8001`.

## Application hardening

- **Strict console security**: password sign-in throttling, `X-CSRF-Token` on
  every mutation, strict `Content-Security-Policy`, `X-Frame-Options`,
  `Referrer-Policy: no-referrer`, and `X-Content-Type-Options: nosniff`.
- **Replay protection**: ONVIF nonces are single-use with a 300 s default clock
  skew window (`OSPREY_ONVIF_MAX_SKEW_SECONDS`).
- **Input bounds**: SOAP bodies capped at 256 KiB before XML parsing; Frigate
  URLs validated to `http`/`https` without embedded credentials, query strings,
  or fragments.
- **Least-privilege tokens**: Assist gets a scoped token that cannot delete
  presets or touch `focusPosition`/`irLedLevel`/`irLedMode`/`wdr`; Kestrel can
  use a separate read-only `listen.link_token_file` limited to `GET /arrival`
  and `GET /survey/frigate.json`.
- **Secret files**: prefer `*_FILE` env vars and systemd `LoadCredential`. On
  NixOS, both `osprey.service` and `osprey-assist.service` run as hardened
  `DynamicUser` units with `PrivateUsers` and score `1.2` in
  `systemd-analyze security`.
- **One-shot setup token**: lives only in memory, expires in 1 hour, is
  consumed on save, and is stripped from the browser URL bar immediately.

## Privacy zones: honest boundary

Privacy zones drawn in the Osprey Console black out rectangles per preset from:

- Live browser preview & snapshots
- Preset thumbnails
- Every frame Assist reads or sends to an AI model

They do **not** write a mask to the camera itself (`camera_side.supported: false`)
and do **not** alter raw RTSP or ONVIF streams. Optionally, each zone can be
offered to Frigate as a privacy mask, always after explicit approval.

## Full references

- [Security Guide (`docs/security.md`)](../docs/security.md)
- [Authentication (`docs/authentication.md`)](../docs/authentication.md)
- [Protect Guard (`docs/protect-guard.md`)](../docs/protect-guard.md)
