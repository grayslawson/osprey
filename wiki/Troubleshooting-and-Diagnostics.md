# Troubleshooting and Diagnostics

When something misbehaves, work from facts outward: run `osprey doctor`,
inspect `/healthz` and the Console **Health** tab, then check the specific
symptom below.

## First stops

### 1. Run `osprey doctor`

```sh
docker compose -f compose.release.yaml exec osprey osprey doctor
```

Or from a source checkout:

```sh
./scripts/osprey doctor
```

It validates configuration syntax, ports, TLS certificate state, camera
reachability, RTSP/ONVIF endpoints, and security posture with stable exit codes.

### 2. Query health & metrics endpoints

All three are read-only and never expose MAC addresses, IPs, preset names, or
credentials:

| Endpoint | Purpose |
|---|---|
| `GET http://<host>:8000/healthz` | Overall health (`200` healthy / `503` unhealthy), `version`, per-track `last_frame_age`, `ptz.recovery` |
| `GET http://<host>:8000/readyz` | Readiness probe for orchestrators |
| `GET http://<host>:8000/metrics` | Prometheus-format counters and gauges |

### 3. Tail recent logs

```sh
docker compose -f compose.release.yaml logs --tail 200 osprey
```

## Common symptoms & fixes

### Camera never connects (`"camera": false`)

- **Not adopted yet**: run the setup wizard's adopt step or
  `osprey adopt --camera 192.0.2.20` (`ubnt`/`ubnt` after factory reset).
- **Still managed by Protect**: remove it from Protect, factory-reset the
  camera, adopt into Osprey, then run `osprey protect-guard`.
- **Blocked ports / VLAN**: verify TCP `7442`, `7444`, and `7550` are open from
  the camera subnet to `OSPREY_HOST`.
- **Bridged container**: camera scans (`UDP 10001`) and WS-Discovery (`UDP 3702`)
  do not cross Docker bridges. Use host networking, or enter the camera IP and
  click **Look up** in the wizard.
- **Allow-list mismatch**: check logs for `rejected unregistered camera` or
  `rejecting media ingest from unregistered peer`.

### No video or `503 Service Unavailable`

- RTSP returns `503` with `Retry-After` until the camera pushes its first frame
  on TCP `7550`. Tracks silent for 30 s mark `/healthz` as `degraded`.
- `404` on `/video3` usually means only `video1` and `video2` are armed (the
  Home Assistant app default).
- Test directly from the Frigate host:

```sh
ffprobe -rtsp_transport tcp rtsp://osprey:RTSP_PASSWORD@192.0.2.10:8554/video2
```

- Home Assistant ONVIF errors with `"no H.264 streams available"`: switch at
  least one track to `h264` in Settings.

### Frigate autotracking stops or fights manual hold

- Check the **Lease Pill** in the console.
- Confirm Frigate's ONVIF username is `frigate` (or listed in
  `ptz.autotrack_users`). Pre-`0.9.0b7` installs defaulted to `osprey`.
- Confirm `onvif.tls_insecure: false` in Frigate YAML.
- Verify a `home` preset exists and matches `return_preset`.

### `PTZ motor state timeout`

Logged when a move runs 15 s without an idle report. The motor state becomes
`UNKNOWN` while Osprey polls `GetCurrentPosition`. If it persists:

1. Click **Recover PTZ** on the Live tab to recycle the `ptz1` channel.
2. Check `/healthz` for `ptz.unanswered_position_requests` and `ptz.recovery`.
3. Look for `PTZ watchdog:` in logs (Osprey attempts channel recovery before
   ever requesting a camera reboot, capped at twice).

### Soft / out-of-focus picture on G5 PTZ

Measured hardware issue on G5 PTZ: zoom nudges and ISP `focusPosition` calls do
not reliably recover a stuck soft lens, whereas a camera reboot does. Osprey
Assist guards preset re-aims with visual before/after sharpness checks so it
never saves a softer preset.

## Getting help

When opening a GitHub issue, attach a redacted `osprey probe` bundle (never a
raw `--dump` file) and strip all passwords, private IPs, MAC addresses, and
recordings.

- [Full Troubleshooting Guide (`docs/troubleshooting.md`)](../docs/troubleshooting.md)
- [FAQ (`docs/faq.md`)](../docs/faq.md)
- [PTZ Health (`docs/ptz-health.md`)](../docs/ptz-health.md)
