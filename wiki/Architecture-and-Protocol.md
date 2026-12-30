# Architecture and Protocol

Osprey is split cleanly down the middle around a typed **device model**
(`src/osprey/model.py`). The north face exposes standard ONVIF and RTSP; the
south face speaks the private UniFi camera wire protocol through
[`pyunifiwire`](https://github.com/rjmotion/pyunifiwire). Neither side knows
about the other's wire format.

## The seam

```mermaid
flowchart TB
  subgraph North["North Face (Standards)"]
    onvif["ONVIF SOAP/HTTP :8000 (Primary) & :8001 (Media-only)"]
    wsd["WS-Discovery UDP :3702"]
    rtsp["RTSP Server TCP :8554 (H.264 / H.265 / AAC)"]
    web["Operator Console & /api/v1"]
  end
  subgraph Core["Core (Shared Vocabulary)"]
    model["Device Model (Camera, Tracks, Presets, Motion)"]
    arb["Arbitration & Movement Lease"]
    priv["Privacy Zone Masking (Console / Snapshots / Assist)"]
  end
  subgraph South["South Face (UniFi Wire Protocol)"]
    ctrl["Control WS :7442 (subprotocol: secure_transfer)"]
    ptz["PTZ WS :7442 (subprotocol: ptz1)"]
    media["Media Ingest TCP :7550 (extendedFlv)"]
    snap["Snapshot Upload TCP :7444 (HTTPS POST)"]
    disc["Discovery UDP :10001 / Custody HTTPS :443"]
  end
  North <--> Core
  Core <--> South
```

Because every boundary talks exclusively to the device model, Osprey's entire
test suite runs without a physical camera, Frigate instance, or MQTT broker.

## Southbound: UniFi camera wire protocol (`pyunifiwire`)

Every protocol behavior documented here was measured against a real UniFi
Protect controller (7.1.77) and real UVC G5 PTZ hardware (5.3.95 and 5.5.13.67).

### 1. Discovery (UDP `10001`)

The controller probes `255.255.255.255:10001` and multicast group
`233.89.188.1:10001` with the 4-byte packet `01 00 00 00`. Cameras respond with
TLV fields carrying IP/MAC, firmware string, hostname, platform, `DEVICE_ID`,
`GUID`, and `SYSTEM_ID`.

> [!NOTE]
> `SYSTEM_ID` is **little-endian** in UDP discovery (`9b a5` = `0xa59b`), but
> big-endian hex (`0xa59b`) in the WebSocket `camera-model` HTTP header.
> Sending a model name instead of the hex ID causes an immediate `400` close.

### 2. Control channel (TLS WebSocket `:7442`)

After adoption (`POST /api/1.2/manage` over HTTPS `:443`), **the camera dials
Osprey** on `/camera/1.0/ws` over TLS using WebSocket subprotocol
`secure_transfer`. It presents a self-signed certificate and does not validate
the controller's certificate.

Every message is a UTF-8 JSON envelope sent inside a binary WebSocket frame:

```json
{
  "from": "ubnt_avclient",
  "to": "UniFiVideo",
  "functionName": "ubnt_avclient_hello",
  "messageId": 10001,
  "inResponseTo": 0,
  "payload": {},
  "responseExpected": false,
  "timeStamp": "2026-07-25T22:00:07.798+00:00"
}
```

Key sequencing invariants:

- **Never speak first.** The camera pings `timeSync` until its clock converges,
  then transmits `ubnt_avclient_hello`. Every `timeSync` must be answered.
- **Hello reply is the gate.** Osprey answers with a null `controllerUuid` and
  `overrideUuid: true`.
- **Ack-gated settings suite.** Message `N+1` waits until message `N` is
  acknowledged. Bursting causes the camera to reset the channel.
- **Scan for `{`.** Frames may carry leading bytes before the JSON object;
  `pyunifiwire` scans for the opening brace rather than assuming offset `0`.

### 3. PTZ subchannel (`ptz1`)

Osprey sends `EnablePtzControl` pointing back to its own WebSocket endpoint.
The camera opens a second TLS WebSocket negotiating subprotocol `ptz1`.

There is no absolute-move verb on the wire. Moving to a coordinate is a
two-step command: `Preset` with `action: config` followed immediately by
`action: go`. Position is both polled (`GetCurrentPosition`) and pushed
(`EventMotorState`).

### 4. Media ingest (`TCP :7550`, `extendedFlv`)

When Osprey arms a video track with a `destinations` address, the camera
dials TCP `7550` and pushes `extendedFlv`:

- **20-byte inter-tag trailer** instead of standard FLV's 4-byte PreviousTagSize.
- **HEVC under codec id `8`** and **H.264 under codec id `7`**.
- **Length-prefixed parameter sets** rather than standard `hvcC`/`avcC` boxes.
- **Audio**: AAC-LC at 16 kHz.

`pyunifiwire` demuxes `extendedFlv` into Annex-B NAL units with zero
transcoding, and Osprey re-packetizes them into RFC 7798 (HEVC), RFC 6184
(H.264), and RFC 3640 (AAC) RTP streams.

### 5. Snapshot upload (`TCP :7444`)

Osprey issues `GetRequest` with a one-time upload URL on port `7444`; the
camera POSTs the JPEG frame directly back.

## Northbound: Dual-Persona ONVIF & RTSP

Osprey can publish the same physical camera as **two distinct ONVIF devices**:

| Persona | Default Port | PTZ Capability | Intended Consumer |
|---|---|---|---|
| **Primary** | `8000` | Full PTZ + Presets + Events | Frigate autotracking, Home Assistant |
| **Media-only** | `8001` | None (SOAP fault on PTZ calls) | UniFi Protect or read-only NVRs |

Each persona derives its own MAC, serial, hostname, endpoint UUID, and friendly
name (`<Name> (media)`). WS-Discovery returns the media persona first inside a
single unfragmented `< 1472`-byte UDP datagram so a naive client that grabs
the first match gets the safe, non-PTZ device.

### Zero-stall RTSP fanout

- Every client gets a bounded send queue.
- Slow clients drop forward to the next keyframe with in-band SPS/PPS/VPS
  parameter sets instead of stalling camera ingest.
- Silent tracks answer `503 Service Unavailable` with `Retry-After`, and playing
  sessions receive RTCP `BYE` after `STALL_TEARDOWN` seconds of silence.
- RTCP sender reports keep A/V clocks aligned across multiple simultaneous
  subscribers.

## Arbitration & movement leases

Osprey coordinates five actors so they never fight over the motors:

| Actor | Priority / Mechanism | Behaviour |
|---|---|---|
| **Person (Console / MQTT / non-autotracker ONVIF)** | Manual hold (`ptz.manual_hold_sec`, default 30 s) | Immediately preempts patrol/Assist and holds back Frigate autotracking |
| **Frigate autotracking** | ONVIF user in `ptz.autotrack_users` (default `["frigate"]`) | Takes over from in-flight patrol or Assist moves; pauses patrol for `tracking_hold_sec` (default 120 s) |
| **Sentry patrol** | Per-camera movement lease | Yields to people, Frigate, and Assist trials |
| **Osprey Assist / Survey** | Per-camera movement lease (lowest priority) | Stands down during tracking, manual holds, or busy motors; shares its own lease across back-to-back steps |

## Deep dive references

- [Controller Architecture (`docs/architecture.md`)](../docs/architecture.md)
- [Operator API (`docs/api.md`)](../docs/api.md)
- [PTZ Health & Watchdog (`docs/ptz-health.md`)](../docs/ptz-health.md)
