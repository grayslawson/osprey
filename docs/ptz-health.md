# PTZ health, recovery and the home preset

How Osprey detects and recovers a stuck PTZ channel, what `/healthz`,
`/readyz` and `/metrics` report, and how the `home` preset is created and kept.

## What can go wrong

The camera opens a dedicated `ptz1` WebSocket back to Osprey. That socket can
stay open, keepalives and all, after the camera's PTZ process has stopped
answering. Only a motor-state push or a `GetCurrentPosition` reply proves the
PTZ process is alive, so Osprey watches for those and recovers the channel
when they stop.

## Motion state rules

- A move to the position the camera already holds finishes immediately.
- If the camera reaches the target but still reports motor activity,
  `MoveStatus` stays `MOVING` for at most 2 s, which is shorter than Frigate's
  10 s autotracking wait. A target frame marked `ignoreActivity` settles the
  move at once.
- Once real motion has been seen, a final motor frame away from the target ends
  the move and logs a warning (`PTZ move settled off target`). Position-query
  replies do not count as that final frame, because they carry no activity
  word.
- A move is held for at most 15 s. When that time runs out, the state becomes
  `UNKNOWN` (`motor state timeout`) and Osprey asks the camera for its
  position. The first fresh reply clears the error.

## Watchdog and recovery

Osprey counts every position request it sends on `ptz1`, whether it came from
the watchdog or from an ONVIF `GetStatus` call made by Frigate. Any motor reply
or push resets the count. Osprey recycles the `ptz1` socket when
`max_unanswered` requests (default 3) have gone unanswered **and** the oldest
has been silent for at least `min_silence_sec` (default 10 s) while no video
track is live, or when the oldest unanswered request is more than
`reply_timeout_sec` old (default 30 s, regardless of video). Recovery then
sends Disable/Enable PTZ on the management channel. Recovery retries are
bounded and back off exponentially (up to 5 attempts, at most 30 s apart). A
camera that reconnects but still never answers uses up the same attempt
budget, so the loop is never tight. After recovery gives up, it starts again
5 minutes later; each further give-up doubles that wait (10, 20, 40 minutes, up
to 1 hour) until the camera answers again, which resets it.

When recovery gives up, Osprey also asks the camera to reboot (a wedged PTZ
daemon can leave video working), at most twice per rolling hour per camera. A
reboot skipped because of that cap is logged (`camera reboot skipped:`).

While the state is `UNKNOWN`, or while a request is unanswered, Osprey asks for
the position every `probe_interval_sec` (2 s). A healthy idle channel is asked
every `idle_probe_sec` (60 s) so that a silent failure is found before the next
move needs the camera.

The `ptz` block in `osprey.json`, with its defaults:

```json
{
  "ptz": {
    "max_speed": 1000,
    "auto_home": true,
    "reply_timeout_sec": 30.0,
    "min_silence_sec": 10.0,
    "max_unanswered": 3,
    "probe_interval_sec": 2.0,
    "idle_probe_sec": 60.0,
    "presets_file": null,
    "manual_hold_sec": 30.0,
    "isp_baseline": {"hdr": 1},
    "autotrack_users": ["frigate"]
  }
}
```

`max_speed` is described in [configuration](configuration.md#ptz-speed), and
`manual_hold_sec` and `autotrack_users` in
[Frigate integration](frigate-integration.md#manual-control-and-autotracking).

`isp_baseline` is a `ChangeIspSettings` payload re-sent each time a PTZ camera
(re)connects; `{}` sends nothing. The camera ignores several keys (for example
`irLedMode`, `wdr`), so check the reply of `POST /api/v1/cameras/<id>/isp` with `{}`.

History of the `hdr` setting on a G5 PTZ, kept so nobody treats it as a focus fix:
on 2026-11-23 `hdr` was 2 (set by Protect) and the image was soft at the preset zoom,
so `hdr` was set to 1; the camera refuses to return to 2. That was not shown to have
fixed anything. On 2026-11-30 the picture went soft again, and turning HDR off and on
did not restore focus. Only a camera reboot did. The cause of the soft picture is
unknown; see [Image soft for hours on a G5 PTZ](troubleshooting.md#image-soft-for-hours-on-a-g5-ptz).

The operator console's **Recover PTZ** button sends `POST /control/ptz/recover`.
Like the other `/control/*` routes, it requires the admin session and the CSRF
token. It recycles the channel immediately and starts a fresh attempt budget,
even if an earlier recovery gave up.

Log lines to alert on: `PTZ watchdog:` (ERROR), `PTZ recovery timed out`
(ERROR), `PTZ motor state timeout` (WARNING), `PTZ move refused:` (WARNING,
rate-limited to once every 30 s per reason). RTSP client disconnects are
logged at DEBUG.

## Health endpoint

`GET /healthz` on the ONVIF port needs no login and returns JSON. The status is
`200` when Osprey is usable and `503` when no camera is connected, PTZ is
degraded, or an adopted camera has delivered no video frame on any track for
more than 30 s (`status` is `degraded`; a camera that has never sent a frame
counts once Osprey has been up that long). `camera_connected` is whether the
camera's management socket is up; `tracks` holds each track's `last_frame_age`
in seconds, and `video_frame_age_sec` is the smallest of them. The response
holds state and counters only: no MAC address, IP address, preset name or
credential.

```json
{"status":"degraded","camera":true,"camera_connected":true,"adopted":true,
 "uptime_sec":5120,"video_frame_age_sec":0.4,
 "tracks":{"video1":{"last_frame_age":0.4}},
 "ptz":{"ptz":true,"channel":"up","state":"UNKNOWN","error":"motor state timeout",
        "healthy":false,"last_motor_reply_age_sec":42.0,
        "unanswered_position_requests":2,"motion_timeouts":1,"watchdog_recycles":0,
        "recovery":{"active":false,"attempts":0,"max_attempts":5,
                    "waiting_for_callback":false,"exhausted":false},
        "presets":3,"home_preset":true}}
```

`GET /metrics` on the same port is unauthenticated Prometheus text (no labels
other than the track name): `osprey_camera_connected`, `osprey_camera_adopted`,
`osprey_track_last_frame_age_seconds{track=...}`, `osprey_ptz_channel_up`,
`osprey_ptz_watchdog_recycles_total`, `osprey_camera_reboot_requests_total`,
`osprey_camera_reboot_requests_suppressed_total` and `osprey_uptime_seconds`.
The container health check calls `/healthz` and treats anything but `200` as
unhealthy.

For multiple cameras, use `/cameras/{camera-id}/healthz`. When MQTT is enabled,
the same state is also published to `osprey/<device>/state/ptz` (see
[MQTT](mqtt.md)).

## Readiness endpoint

`GET /readyz` on the ONVIF port needs no login and answers a different
question from `/healthz`. `/healthz` asks "is this usable right now"; `/readyz`
asks "can this take work". It returns `200` once the RTSP listener is bound,
the camera has been adopted, and the camera's management socket is up; `503`
otherwise. The body holds state only, like `/healthz`.

```json
{"status":"ready","camera":true,"camera_connected":true,"adopted":true,"rtsp":true}
```

`status` is `waiting` before a camera is adopted, and `not ready` once a camera
is known but the listeners or the camera connection are not up yet. Use
`/readyz` for a container readiness probe or a load-balancer check, and
`/healthz` for a liveness probe and for alerting: a degraded PTZ channel makes
`/healthz` fail but leaves `/readyz` alone, because Osprey can still serve
video and ONVIF calls.

For multiple cameras, use `/cameras/{camera-id}/readyz`.

## Home preset and persistence

The camera stores preset slots itself, but it has no known command for listing
them back. Osprey keeps its own table of named positions in
`osprey-presets.json`, next to the TLS certificate in the writable state
directory. You can change the location with `ptz.presets_file` or the
`OSPREY_PRESETS_FILE` environment variable. Osprey reloads the table when the
camera connects, then writes the slots back to the camera once per process
start. Writing a slot never moves the camera.

If no preset named `home` exists (case-insensitive) when the first confirmed
position arrives, Osprey saves the current position as `home` and logs a
warning. This does not move the camera. To turn it off, set
`ptz.auto_home: false`. To replace the automatic home, point the camera where
you want it and click **Save current view as home**, or call ONVIF
`SetHomePosition`. ONVIF `GotoHomePosition` moves to that preset, and
`HomeSupported` is advertised.

After `home` is first created, restart Frigate or reinitialize its ONVIF
connection so that it reloads the preset list. See
[Frigate integration](frigate-integration.md#presets).

### Upgrade and rollback

The first start of a release with this feature creates `osprey-presets.json`.
Presets saved before that lived only in memory, so save them again. An older
release ignores the file and the `ptz` block.
