# Frigate Autotracking Guide

Osprey exposes your UniFi G5 PTZ as a standard ONVIF camera with zero-transcode
RTSP streams. Frigate handles detection, recording, retention, and autotracking
exactly as it would with any native ONVIF PTZ camera.

## Minimal Frigate camera block

The setup wizard generates this block with your real address and passwords
filled in (and can optionally write it to Frigate for you). Manual equivalent:

```yaml
cameras:
  driveway_ptz:
    ffmpeg:
      inputs:
        - path: rtsp://osprey:RTSP_PASSWORD@192.0.2.10:8554/video1
          roles: [record]
        - path: rtsp://osprey:RTSP_PASSWORD@192.0.2.10:8554/video3
          roles: [detect]
    detect:
      width: 640
      height: 360
    zones:
      ptz_viewport:
        coordinates: 0,0,1,0,1,1,0,1
    onvif:
      host: 192.0.2.10
      port: 8000
      user: frigate
      password: ONVIF_PASSWORD
      tls_insecure: false
      autotracking:
        enabled: true
        track: [person]
        required_zones: [ptz_viewport]
        return_preset: home
```

> [!IMPORTANT]
> Keep `onvif.tls_insecure: false`. Frigate interprets `true` as "skip
> WS-Security PasswordDigest", and Osprey rejects unauthenticated calls in
> secure mode.

## Track resolutions and codecs

Osprey arms up to three native camera encoder streams without transcoding:

| Track | Resolution | Default (Container / NixOS / Wheel) | Default (Home Assistant App) |
|---|---|---|---|
| `video1` | `2688×1512` | H.264 | H.264 |
| `video2` | `1280×720` | H.264 | H.265 |
| `video3` | `640×360` | H.264 | Not armed by default |

Keep **at least one H.264 track** active: Home Assistant's ONVIF integration
refuses H.265-only devices, and browser WebCodecs live view uses H.264 directly
at full resolution. H.265 saves recording storage and works well for Frigate
`record` once you verify your client player supports it.

## Presets and the `home` rule

- On first confirmed motor position, Osprey automatically creates a `home`
  preset (disable with `ptz.auto_home: false`).
- Frigate caches the ONVIF preset list at startup and **lowercases** preset
  names. Use distinct lowercase tokens such as `home`, `front-door`, `driveway`,
  and `lower-gate`.
- After adding or renaming presets in Osprey, restart Frigate (or re-save its
  camera ONVIF config) so Frigate reloads the list.

## Calibration

Frigate needs `movement_weights` to predict where a moving person will land
after a pan/tilt step:

1. Stop any active [Sentry patrol](../docs/sentry.md).
2. Ensure no person moves the camera from the console, MQTT, or another client.
3. Verify the `home` preset exists and is clear of obstructions.
4. Temporarily enable:

```yaml
onvif:
  autotracking:
    calibrate_on_startup: true
```

5. Start Frigate, watch it run small pan/tilt probes and save
   `movement_weights`, then immediately set `calibrate_on_startup: false`.
6. Recalibrate any time you change `ptz.max_speed`.

> [!TIP]
> Track `person` only when running a patrol. Frigate lacks label priority and
> will lock onto a parked `car` inside `required_zones`, holding the camera for
> minutes while people walk past.

## Arbitration and manual hold

Osprey identifies Frigate by its ONVIF username (`frigate` by default, or any
name listed in `ptz.autotrack_users`).

- Credentials created before `0.9.0b7` used `osprey` as the ONVIF user. Rename
  it to `frigate` (or add `osprey` to `ptz.autotrack_users`) so Frigate's own
  moves do not trigger a manual hold against itself.
- Whenever a human operator pans from the console, MQTT, or a non-autotracker
  ONVIF user, Osprey holds back Frigate PTZ commands for `ptz.manual_hold_sec`
  (default `30` seconds), then resumes autotracking smoothly.
- Check the header **Lease Pill** in the Osprey Console (`Free`, `Sentry`,
  `Assist`, `Hand control, N s`, or `Frigate tracking`) to verify who owns the
  head at any moment.

## Full reference

- [Frigate Integration (`docs/frigate-integration.md`)](../docs/frigate-integration.md)
- [Sentry Patrol (`docs/sentry.md`)](../docs/sentry.md)
- [Frigate Connection Settings (`docs/frigate-connection.md`)](../docs/frigate-connection.md)
