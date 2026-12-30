<h1 align="center">pyunifiwire</h1>

<p align="center">
  The wire protocol UniFi Protect cameras and controllers speak to each other, implemented with the Python standard library only.
</p>

<p align="center">
  <img alt="Python 3.13+" src="https://img.shields.io/badge/python-3.13%2B-3776ab?style=flat-square">
  <img alt="Dependencies: none" src="https://img.shields.io/badge/dependencies-none-2f6f54?style=flat-square">
  <img alt="Typing: mypy strict" src="https://img.shields.io/badge/typing-mypy%20strict-1d4ed8?style=flat-square">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-2f6f54?style=flat-square"></a>
</p>

---

Measured off a real controller and a real camera, not guessed. `pyunifiwire` handles the byte-level framing that stays identical on both ends. It has no opinion about adoption, camera settings, or PTZ policy.

```python
from unifiwire import envelope, flv, hevc, ws

message = envelope.decode(frame_payload)  # what the camera just said
message.function_name                     # 'ubnt_avclient_hello'

for tag in flv.Deframer().feed(chunk):    # push stream, tag by tag
    if tag.kind is flv.TagType.VIDEO and tag.is_keyframe:
        units = hevc.split_nalus(hevc.video_packet(tag.body).payload)
```

## Why it exists

UniFi cameras do not speak ONVIF or RTSP to their controller. They speak a private protocol: a JSON envelope over a TLS WebSocket, plus video pushed over plain TCP inside an FLV variant with **20 bytes between tags instead of 4** and **HEVC under codec id 8**, which standard demuxers do not map. Osprey's controller and its fake-camera test harnesses share this package, so a protocol bug fails on both sides at once.

```mermaid
flowchart LR
  subgraph Control ["Control (TLS WebSocket)"]
    direction LR
    certs["certs"] --> ws["ws / wsclient"] --> env["envelope"]
  end
  subgraph Media ["Video Push (TCP)"]
    direction LR
    flv["flv (extendedFlv)"] --> amf["amf"]
    flv --> hevc["hevc / annexb"]
  end
  disc["discovery (UDP 10001 TLV)"]
```

## Modules

| Module | What it covers |
| --- | --- |
| `envelope` | JSON envelope for control messages: `functionName`, `messageId`, `inResponseTo`, sender, and recipient |
| `ws` | RFC 6455 framing and server-side upgrade handshake |
| `wsclient` | Client-side handshake matching real cameras header for header, plus masked frames |
| `flv` | `extendedFlv` container (flags `0x07`, 16-byte inter-tag trailer, split-read-safe tag parser) |
| `hevc` | `hvcC` parameter sets, length-prefixed NAL units, and AAC `AudioSpecificConfig` |
| `annexb` | Annex B to/from `hvcC`, for feeding ordinary `.h265` streams to a controller |
| `amf` | Minimal AMF0 codec for stream metadata tags |
| `discovery` | UDP `10001` probe and TLV response returned before adoption |
| `certs` | Self-signed certificate generation used by both ends |

Full wire-format notes live in [`SPEC.md`](SPEC.md).

## Install

> [!NOTE]
> This copy is not published to PyPI under its own name. The `pyunifiwire` package on PyPI belongs to the upstream project, so `pip install pyunifiwire` installs different code.

Install from the Osprey repository:

```sh
pip install ./pyunifiwire
# or without a local checkout:
pip install "git+https://github.com/grayslawson/osprey.git#subdirectory=pyunifiwire"
```

The `osprey-ptz` wheel bundles `unifiwire`, so Osprey users do not need to install it separately. Requires Python 3.13+, zero runtime dependencies, ships `py.typed`, and passes `mypy --strict`.

## Testing

```sh
./test.sh   # runs mypy --strict and pytest; no network or hardware needed
```

## Scope

- Not a UniFi Protect **API** client (see [`uiprotect`](https://github.com/uilibs/uiprotect) or [`pyunifi`](https://github.com/finish06/pyunifi)).
- Not a bridge for adding third-party cameras to Protect (see [`unifi-cam-proxy`](https://github.com/keshavdv/unifi-cam-proxy)).
- Independent project, not affiliated with or endorsed by Ubiquiti Inc.

## Osprey ecosystem

| Repository | Role |
| --- | --- |
| [`osprey`](https://github.com/grayslawson/osprey) | PTZ controller, RTSP/ONVIF server, browser console, and optional Assist/Survey process |
| [`pyunifiwire`](https://github.com/grayslawson/osprey/tree/main/pyunifiwire) | Zero-dependency UniFi camera wire-protocol library (this directory) |
| [`raptor-vision`](https://github.com/grayslawson/raptor-vision) | Scene-understanding library and guarded Frigate config writer |
| [`kestrel`](https://github.com/grayslawson/kestrel) | AI auto-configuration sidecar for Frigate zones, masks, profiles, and event analysis |
| [`osprey-ha-apps`](https://github.com/grayslawson/osprey-ha-apps) | Home Assistant app repository for Osprey |
| [`homebrew-osprey`](https://github.com/grayslawson/homebrew-osprey) | Homebrew tap for the `osprey` diagnostics CLI |
| [`chocolatey-packages`](https://github.com/grayslawson/chocolatey-packages) | Chocolatey packages for the Windows Compose/diagnostics launcher |

## License

MIT. See [`LICENSE`](LICENSE).
