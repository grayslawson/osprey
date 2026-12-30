"""The ONVIF front end: SOAP in, SOAP out, and a real HTTP client. No camera.

Requests here are written the way clients actually send them, so the tests fail if
a namespace, token or coordinate convention drifts.
"""

from __future__ import annotations

import io
import os
import http.client
import json
import logging
from osprey.logbuffer import LogBuffer, redact
import subprocess
from http import HTTPStatus
from typing import Any, cast
from xml.etree import ElementTree

import pytest

from osprey import onvif
from osprey.model import Camera, Position, Preset
from tests_support import PAN_RANGE, TILT_RANGE, ZOOM_RANGE, a_camera


class Recorder:
    """A backend that records what the front end asked the controller to do."""

    def __init__(self, camera: Camera | None) -> None:
        self.camera = camera
        self.absolute: list[Position] = []
        self.speeds: list[int] = []
        self.presets_gone: list[int] = []
        self.preset_gotos: list[tuple[int, int]] = []
        self.image: bytes | None = b"\xff\xd8jpeg"

    def backend(self) -> onvif.Backend:
        return onvif.Backend(
            camera=lambda: self.camera,
            stream_uri=lambda token: f"rtsp://10.0.0.1:8554/{token}",
            snapshot_uri=lambda token: f"http://10.0.0.1:8000/snapshot/{token}",
            snapshot=lambda: self.image,
            move_absolute=self._move,
            goto_preset=self._goto,
            set_preset=self._set_preset,
            remove_preset=self._remove,
            telemetry=self._telemetry,
        )

    def _telemetry(self) -> dict[str, dict[str, object]]:
        return {
            "video1": {
                "rate_bps": 1_000_000.0,  # 8 Mbps
                "series": [1.0, 4.0, 2.0, 8.0],
                "bytes_in": 5_000_000,
                "frames": 300,
                "keyframes": 6,
                "subscribers": 1,
                "playable": True,
            }
        }

    def _move(self, position: Position, speed: int) -> bool:
        self.absolute.append(position)
        self.speeds.append(speed)
        return True

    def _goto(self, index: int, speed: int) -> bool:
        self.preset_gotos.append((index, speed))
        return True

    def _set_preset(self, name: str, index: int | None) -> int | None:
        assigned = index if index is not None else 7
        if self.camera is not None:
            self.camera.presets[assigned] = Preset(assigned, name, Position())
        return assigned

    def _remove(self, index: int) -> bool:
        self.presets_gone.append(index)
        return True


def open_auth() -> onvif.AdminAuth:
    """The explicit development opt-out; the default console is locked."""
    return onvif.AdminAuth(allow_anonymous=True)


def services(camera: Camera | None = None) -> tuple[onvif.Services, Recorder]:
    recorder = Recorder(camera if camera is not None else a_camera())
    return onvif.Services(recorder.backend(), host="10.0.0.1", port=8000, auth=open_auth()), recorder


def services_before_adoption() -> tuple[onvif.Services, Recorder]:
    """No camera has connected yet — the front end still has to answer."""
    recorder = Recorder(None)
    return onvif.Services(recorder.backend(), host="10.0.0.1", port=8000, auth=open_auth()), recorder


def request(
    action: str,
    body: str = "",
    namespace: str = "tds",
    namespace_uri: str = "urn:x",
) -> onvif.Call:
    payload = onvif.envelope(
        f'<{namespace}:{action} xmlns:{namespace}="{namespace_uri}">{body}</{namespace}:{action}>'
    )
    call = onvif.parse_call(payload.encode())
    assert call is not None
    return call


def ask(service: onvif.Services, action: str, body: str = "") -> str:
    return service.handle(request(action, body))


def subscription_id(body: str) -> str:
    address = text_of(body, "Address")
    assert address is not None and "?sub=" in address
    return address.partition("?sub=")[2]


def text_of(xml: str, local: str) -> str | None:
    root = ElementTree.fromstring(xml)
    for element in root.iter():
        if onvif.local_name(element.tag) == local:
            return (element.text or "").strip()
    return None


def attributes_of(xml: str, local: str) -> dict[str, str]:
    root = ElementTree.fromstring(xml)
    for element in root.iter():
        if onvif.local_name(element.tag) == local:
            return dict(element.attrib)
    return {}


# ------------------------------------------------------------------------ device


def test_device_information_is_osprey_not_the_physical_camera() -> None:
    service, _ = services()
    body = ask(service, "GetDeviceInformation")
    assert text_of(body, "Manufacturer") == "Osprey"
    assert text_of(body, "Model") == "Osprey UVC G5 PTZ"
    assert text_of(body, "FirmwareVersion") == "5.3.95"
    serial = text_of(body, "SerialNumber")
    assert serial is not None and serial.startswith("OSP")
    assert "AABBCCDDEEFF" not in body, "the physical camera's MAC must never be our identity"


def test_capabilities_point_at_our_own_services() -> None:
    service, _ = services()
    body = ask(service, "GetCapabilities")
    for path in (onvif.MEDIA_PATH, onvif.PTZ_PATH, onvif.EVENTS_PATH, onvif.IMAGING_PATH):
        assert f"http://10.0.0.1:8000{path}" in body
    assert "<tt:WSPullPointSupport>true</tt:WSPullPointSupport>" in body


def test_services_list_names_all_five() -> None:
    service, _ = services()
    body = ask(service, "GetServices")
    assert body.count("<tds:Service>") == 5


def test_device_and_ptz_service_capabilities_use_their_own_contracts() -> None:
    service, _ = services()

    device = service.handle(
        request(
            "GetServiceCapabilities",
            namespace="tds",
            namespace_uri=onvif.NAMESPACES["tds"],
        )
    )
    ptz_body = service.handle(
        request(
            "GetServiceCapabilities",
            namespace="tptz",
            namespace_uri=onvif.NAMESPACES["tptz"],
        )
    )

    assert "<tds:GetServiceCapabilitiesResponse>" in device
    assert "<tptz:GetServiceCapabilitiesResponse>" in ptz_body
    assert 'MoveStatus="true"' in ptz_body
    assert 'StatusPosition="true"' in ptz_body


def test_ptz_service_capabilities_do_not_overclaim_before_adoption() -> None:
    service, _ = services_before_adoption()
    body = service.handle(
        request(
            "GetServiceCapabilities",
            namespace="tptz",
            namespace_uri=onvif.NAMESPACES["tptz"],
        )
    )

    assert 'MoveStatus="false"' in body
    assert 'StatusPosition="false"' in body


def test_scopes_declare_ptz_only_for_a_ptz_camera() -> None:
    service, _ = services()
    assert "onvif://www.onvif.org/type/ptz" in ask(service, "GetScopes")
    fixed, _ = services(a_camera(ptz=False))
    assert "onvif://www.onvif.org/type/ptz" not in ask(fixed, "GetScopes")


def test_an_unknown_action_is_a_fault_not_a_crash() -> None:
    service, _ = services()
    assert "s:Fault" in ask(service, "GetDot11Status")


def test_unparseable_body_is_rejected() -> None:
    assert onvif.parse_call(b"<not xml") is None
    assert onvif.parse_call(onvif.envelope("").encode()) is None


# ------------------------------------------------------------------------- media


def test_profiles_describe_the_encoding_and_carry_the_ptz_configuration() -> None:
    service, _ = services()
    body = ask(service, "GetProfiles")
    assert body.count("<trt:Profiles") == 3, "one profile per armed track"
    assert "<tt:Encoding>H264</tt:Encoding>" in body, "default codec"
    assert f'token="{onvif.PTZ_CONFIG}"' in body


def test_profiles_omit_ptz_for_a_fixed_camera() -> None:
    service, _ = services(a_camera(ptz=False))
    assert onvif.PTZ_CONFIG not in ask(service, "GetProfiles")


def _encoder_config(token: str, encoding: str) -> str:
    return (
        f'<trt:Configuration xmlns:trt="urn:x" token="{token}">'
        f'<tt:Encoding xmlns:tt="urn:y">{encoding}</tt:Encoding></trt:Configuration>'
    )


def test_set_video_encoder_configuration_asks_the_controller_to_rearm() -> None:
    recorded: list[tuple[str, str]] = []

    def rearm(token: str, codec: str) -> bool:
        recorded.append((token, codec))
        return True

    camera = a_camera()
    backend = onvif.Backend(
        camera=lambda: camera,
        stream_uri=lambda token: f"rtsp://10.0.0.1/{token}",
        snapshot_uri=lambda token: f"http://10.0.0.1/{token}",
        set_encoder=rearm,
    )
    service = onvif.Services(backend, host="10.0.0.1", port=8000)
    body = ask(service, "SetVideoEncoderConfiguration", _encoder_config("video2", "H265"))
    assert "SetVideoEncoderConfigurationResponse" in body
    assert recorded == [("video2", "h265")]


def test_set_video_encoder_rejects_an_unknown_channel() -> None:
    service, _ = services()
    body = ask(service, "SetVideoEncoderConfiguration", _encoder_config("nope", "H264"))
    assert "Fault" in body


def test_set_video_encoder_rejects_an_unsupported_encoding() -> None:
    service, _ = services()
    body = ask(service, "SetVideoEncoderConfiguration", _encoder_config("video1", "VP9"))
    assert "Fault" in body


def test_stream_uri_is_the_rtsp_url_for_that_profile() -> None:
    service, _ = services()
    body = ask(service, "GetStreamUri", "<ProfileToken>video2</ProfileToken>")
    assert text_of(body, "Uri") == "rtsp://10.0.0.1:8554/video2"


def test_snapshot_uri_is_served_by_us() -> None:
    service, _ = services()
    body = ask(service, "GetSnapshotUri", "<ProfileToken>video1</ProfileToken>")
    assert text_of(body, "Uri") == "http://10.0.0.1:8000/snapshot/video1"


def test_unknown_profile_is_a_fault() -> None:
    service, _ = services()
    assert "s:Fault" in ask(service, "GetProfile", "<ProfileToken>nope</ProfileToken>")


def test_encoder_configurations_match_the_tracks() -> None:
    service, _ = services()
    body = ask(service, "GetVideoEncoderConfigurations")
    assert body.count("<trt:Configurations") == 3


# --------------------------------------------------------------------------- PTZ


def test_status_reports_the_position_in_onvif_units() -> None:
    service, _ = services()
    body = ask(service, "GetStatus")
    position = attributes_of(body, "PanTilt")
    assert abs(float(position["x"]) - PAN_RANGE.to_normalised(18000)) < 1e-4
    assert abs(float(position["y"]) - TILT_RANGE.to_normalised(13000)) < 1e-4
    zoom = attributes_of(body, "Zoom")
    assert abs(float(zoom["x"]) - 0.5) < 0.01, "ONVIF zoom is 0..1, not -1..1"
    assert text_of(body, "PanTilt") is not None


def test_status_says_moving_while_the_head_is_moving() -> None:
    camera = a_camera()
    camera.motion.update(camera.motion.position, activity=1)
    service, _ = services(camera)
    assert "MOVING" in ask(service, "GetStatus")


def test_status_reports_unknown_and_an_error_when_ptz_disconnects() -> None:
    camera = a_camera()
    camera.motion.disconnect()
    service, _ = services(camera)

    body = ask(service, "GetStatus")

    assert "UNKNOWN" in body
    assert text_of(body, "Error") == "PTZ channel unavailable"


def test_absolute_move_converts_to_motor_units() -> None:
    service, recorder = services()
    ask(
        service,
        "AbsoluteMove",
        '<Position><PanTilt x="-1.0" y="1.0"/><Zoom x="1.0"/></Position>',
    )
    # ONVIF +Y = up, and this camera's tilt axis is inverted, so y=1.0 (fully up)
    # maps to the tilt *minimum*. The extremes still land on the camera's limits.
    assert recorder.absolute == [
        Position(pan=PAN_RANGE.minimum, tilt=TILT_RANGE.minimum, zoom=ZOOM_RANGE.maximum, focus=50)
    ], "the extremes must land on the camera's own limits, and focus is preserved"


def test_relative_move_is_applied_to_the_current_position() -> None:
    service, recorder = services()
    ask(service, "RelativeMove", '<Translation><PanTilt x="0.1" y="0"/></Translation>')
    moved = recorder.absolute[0]
    span = PAN_RANGE.maximum - PAN_RANGE.minimum
    assert moved.pan == round(18000 + 0.1 * span / 2)
    assert moved.tilt == 13000, "an axis the client left out must not move"


def test_relative_zoom_uses_the_announced_motor_span_and_preserves_other_axes() -> None:
    service, recorder = services()

    ask(service, "RelativeMove", '<Translation><Zoom x="0.2"/></Translation>')

    moved = recorder.absolute[0]
    assert moved == Position(
        pan=18000,
        tilt=13000,
        zoom=365 + round(0.2 * (ZOOM_RANGE.maximum - ZOOM_RANGE.minimum)),
        focus=50,
    )


@pytest.mark.parametrize(
    ("translation", "expected"),
    [("9", ZOOM_RANGE.maximum), ("-9", ZOOM_RANGE.minimum)],
)
def test_relative_zoom_clamps_to_the_announced_motor_endpoints(
    translation: str, expected: int
) -> None:
    service, recorder = services()

    ask(
        service,
        "RelativeMove",
        f'<Translation><Zoom x="{translation}"/></Translation>',
    )

    assert recorder.absolute[0].zoom == expected


def test_frigate_style_fov_pan_tilt_and_relative_zoom_share_one_target() -> None:
    camera = a_camera()
    camera.motion.update(
        Position(pan=18000, tilt=13000, zoom=ZOOM_RANGE.minimum, focus=50), activity=0
    )
    service, recorder = services(camera)

    ask(
        service,
        "RelativeMove",
        '<Translation><PanTilt x="1" y="0" '
        f'space="{onvif.FOV_TRANSLATION_SPACE}"/><Zoom x="0.2"/></Translation>',
    )

    moved = recorder.absolute[0]
    assert moved.pan == 18000 + 4985, "pan uses the pre-move wide field of view"
    assert moved.tilt == 13000
    assert moved.zoom == round(0.2 * (ZOOM_RANGE.maximum - ZOOM_RANGE.minimum))


def test_zoom_only_and_combined_moves_report_axis_specific_status() -> None:
    camera = a_camera()
    service, _ = services(camera)
    current = camera.motion.position
    zoom_target = Position(
        pan=current.pan,
        tilt=current.tilt,
        zoom=ZOOM_RANGE.maximum,
        focus=current.focus,
    )

    assert camera.motion.begin(zoom_target)
    zoom_status = ask(service, "GetStatus")
    assert (
        "<tt:MoveStatus><tt:PanTilt>IDLE</tt:PanTilt>"
        "<tt:Zoom>MOVING</tt:Zoom></tt:MoveStatus>"
    ) in zoom_status
    camera.motion.update(zoom_target, activity=0)

    combined_target = Position(
        pan=current.pan + 10,
        tilt=current.tilt,
        zoom=ZOOM_RANGE.minimum,
        focus=current.focus,
    )
    assert camera.motion.begin(combined_target)
    combined_status = ask(service, "GetStatus")
    assert (
        "<tt:MoveStatus><tt:PanTilt>MOVING</tt:PanTilt>"
        "<tt:Zoom>MOVING</tt:Zoom></tt:MoveStatus>"
    ) in combined_status
    camera.motion.update(
        Position(
            pan=combined_target.pan,
            tilt=combined_target.tilt,
            zoom=ZOOM_RANGE.maximum,
            focus=combined_target.focus,
        ),
        activity=1,
    )
    zoom_finishing_status = ask(service, "GetStatus")
    assert (
        "<tt:MoveStatus><tt:PanTilt>IDLE</tt:PanTilt>"
        "<tt:Zoom>MOVING</tt:Zoom></tt:MoveStatus>"
    ) in zoom_finishing_status
    camera.motion.update(combined_target, activity=0)
    idle_status = ask(service, "GetStatus")
    assert (
        "<tt:MoveStatus><tt:PanTilt>IDLE</tt:PanTilt>"
        "<tt:Zoom>IDLE</tt:Zoom></tt:MoveStatus>"
    ) in idle_status


def test_continuous_move_becomes_one_step_rather_than_being_refused() -> None:
    service, recorder = services()
    body = ask(service, "ContinuousMove", '<Velocity><PanTilt x="-0.5" y="0"/></Velocity>')
    assert "ContinuousMoveResponse" in body
    assert recorder.absolute and recorder.absolute[0].pan < 18000


def test_move_is_clamped_to_the_cameras_limits() -> None:
    service, recorder = services()
    ask(service, "AbsoluteMove", '<Position><PanTilt x="-5.0" y="5.0"/></Position>')
    assert recorder.absolute[0].pan == PAN_RANGE.minimum
    # y=+5 (up, past the limit) clamps to the tilt minimum under the inverted axis.
    assert recorder.absolute[0].tilt == TILT_RANGE.minimum


def test_move_without_a_camera_is_a_fault() -> None:
    service, _ = services_before_adoption()
    assert "s:Fault" in ask(service, "AbsoluteMove", '<Position><PanTilt x="0" y="0"/></Position>')


def test_nodes_advertise_the_generic_spaces_clients_look_for() -> None:
    service, _ = services()
    body = ask(service, "GetNodes")
    assert "PanTiltSpaces/PositionGenericSpace" in body
    assert "ZoomSpaces/PositionGenericSpace" in body
    assert "PanTiltSpaces/TranslationGenericSpace" in body


def test_known_g5_advertises_fov_translation_space() -> None:
    service, _ = services()

    nodes = ask(service, "GetNodes")
    options = ask(service, "GetConfigurationOptions")

    assert onvif.FOV_TRANSLATION_SPACE in nodes
    assert onvif.FOV_TRANSLATION_SPACE in options
    assert options.index(onvif.FOV_TRANSLATION_SPACE) < options.index(
        "RelativeZoomTranslationSpace"
    ), "schema alternatives for one space type must remain contiguous"


def test_unknown_ptz_model_does_not_advertise_fov_translation_space() -> None:
    camera = a_camera()
    camera.model = "unknown PTZ"
    service, _ = services(camera)

    assert onvif.FOV_TRANSLATION_SPACE not in ask(service, "GetNodes")
    assert onvif.FOV_TRANSLATION_SPACE not in ask(service, "GetConfigurationOptions")


def test_fov_relative_move_uses_current_wide_angle_geometry() -> None:
    camera = a_camera()
    camera.motion.update(
        Position(pan=18000, tilt=13000, zoom=ZOOM_RANGE.minimum, focus=50), activity=0
    )
    service, recorder = services(camera)

    ask(
        service,
        "RelativeMove",
        '<Translation><PanTilt x="1" y="1" '
        f'space="{onvif.FOV_TRANSLATION_SPACE}"/></Translation>',
    )

    moved = recorder.absolute[0]
    assert moved.pan == 18000 + 4985
    assert moved.tilt == 13000 - 2595


def test_fov_relative_move_interpolates_to_tele_angle_and_clamps_request() -> None:
    camera = a_camera()
    camera.motion.update(
        Position(pan=18000, tilt=13000, zoom=ZOOM_RANGE.maximum, focus=50), activity=0
    )
    service, recorder = services(camera)

    ask(
        service,
        "RelativeMove",
        '<Translation><PanTilt x="8" y="-8" '
        f'space="{onvif.FOV_TRANSLATION_SPACE}"/></Translation>',
    )

    moved = recorder.absolute[0]
    assert moved.pan == 18000 + 2275
    assert moved.tilt == 13000 + 1270


def test_fov_relative_move_clamps_to_motor_endpoints() -> None:
    camera = a_camera()
    camera.motion.update(
        Position(
            pan=PAN_RANGE.maximum - 10,
            tilt=TILT_RANGE.minimum + 10,
            zoom=ZOOM_RANGE.minimum,
            focus=50,
        ),
        activity=0,
    )
    service, recorder = services(camera)

    ask(
        service,
        "RelativeMove",
        '<Translation><PanTilt x="1" y="1" '
        f'space="{onvif.FOV_TRANSLATION_SPACE}"/></Translation>',
    )

    assert recorder.absolute[0].pan == PAN_RANGE.maximum
    assert recorder.absolute[0].tilt == TILT_RANGE.minimum


def test_fov_relative_move_is_refused_without_model_calibration() -> None:
    camera = a_camera()
    camera.model = "unknown PTZ"
    service, recorder = services(camera)

    body = ask(
        service,
        "RelativeMove",
        '<Translation><PanTilt x="0.5" y="0" '
        f'space="{onvif.FOV_TRANSLATION_SPACE}"/></Translation>',
    )

    assert "s:Fault" in body
    assert recorder.absolute == []


def test_profile_ptz_configuration_declares_relative_and_continuous_defaults() -> None:
    # Home Assistant reads move-mode support ONLY from the PTZConfiguration's
    # Default*Space elements in GetProfiles. With just the absolute defaults it
    # marks the camera PTZ-capable but logs "RelativeMove not supported" and
    # no-ops every relative/continuous move (card buttons and onvif.ptz alike).
    service, _ = services()
    body = ask(service, "GetProfiles")
    assert "DefaultRelativePanTiltTranslationSpace" in body
    assert "DefaultContinuousPanTiltVelocitySpace" in body
    assert "DefaultAbsolutePantTiltPositionSpace" in body


def test_configuration_options_advertise_every_move_space() -> None:
    # Home Assistant decides RelativeMove/ContinuousMove/AbsoluteMove support from
    # this response, not from GetNodes. Missing the Spaces block here is what made
    # HA log "RelativeMove not supported" and no-op every PTZ call.
    service, _ = services()
    body = ask(service, "GetConfigurationOptions", "<ConfigurationToken>PTZConfig</ConfigurationToken>")
    assert "PTZConfigurationOptions" in body
    assert "s:Fault" not in body
    assert "RelativePanTiltTranslationSpace" in body
    assert "AbsolutePanTiltPositionSpace" in body
    assert "ContinuousPanTiltVelocitySpace" in body


def test_presets_are_listed_with_normalised_positions() -> None:
    camera = a_camera()
    camera.presets[3] = Preset(3, "gate", Position(pan=500, tilt=8000, zoom=0, focus=0))
    camera.presets[4] = Preset(4, "lower-loitering", Position())
    camera.presets[5] = Preset(5, "back-porch", Position())
    service, _ = services(camera)
    body = ask(service, "GetPresets")
    assert all(
        marker in body
        for marker in (
            'token="3"',
            "<tt:Name>gate</tt:Name>",
            'token="4"',
            "<tt:Name>lower-loitering</tt:Name>",
            'token="5"',
            "<tt:Name>back-porch</tt:Name>",
        )
    )
    assert attributes_of(body, "PanTilt")["x"] == "-1.0000"
    # tilt at its motor minimum reports as fully up (+1) under the inverted axis.
    assert attributes_of(body, "PanTilt")["y"] == "1.0000"


def test_soap_faults_and_events_escape_untrusted_text() -> None:
    assert "&lt;script&gt;" in onvif.fault("<script>")
    event = onvif.Event("topic<&", 'source"', "name", "value&")
    body = event.as_xml()
    assert "topic&lt;&amp;" in body
    assert "source&quot;" in body
    assert "value&amp;" in body


def test_status_page_renders_live_telemetry() -> None:
    service, _ = services()
    page = service.status_page()
    assert page.startswith("<!doctype html>")
    assert "adopted" in page and "bandwidth" in page
    assert "rtsp://10.0.0.1:8554/" in page  # a real track URI from the backend
    assert "<svg" in page and "Mbps" in page  # the bandwidth sparkline + rate
    assert "prefers-color-scheme" in page  # light default, dark follows the OS


def test_status_page_before_adoption_says_waiting() -> None:
    service, _ = services_before_adoption()
    page = service.status_page()
    assert "waiting" in page and "No camera adopted" in page


def test_log_buffer_redacts_secrets_and_limits_endpoint() -> None:
    buffer = LogBuffer(max_records=4)
    record = logging.LogRecord(
        "test.camera", logging.WARNING, __file__, 1,
        "camera password=%s token=%s is unreachable", ("hidden", "opaque"), None,
    )
    buffer.emit(record)
    service, _ = services()
    service.logs = buffer
    payload = service.log_entries(limit=10)
    assert payload["warnings"] == 1
    assert payload["errors"] == 0
    entries = payload["entries"]
    assert isinstance(entries, list) and entries
    message = entries[0]["message"]
    assert isinstance(message, str)
    assert "[redacted]" in message
    assert "hidden" not in message and "opaque" not in message
    safe = redact('request password: "quoted" uri=http://user:secret@example.invalid')
    assert "quoted" not in safe and "secret" not in safe
    assert safe.count("[redacted]") == 2
    for index in range(8):
        buffer.emit(logging.LogRecord("test.camera", logging.INFO, __file__, index, "event %d", (index,), None))
    assert len(buffer.entries(limit=100)) == 4
    assert buffer.entries(limit=1)[0]["message"] == "event 7"


def test_tilt_axis_is_inverted_so_onvif_up_raises_the_head() -> None:
    # The user saw up/down reversed: ONVIF +Y means up, but the camera's tilt
    # value grows as the head drops, so "up" must lower the motor value.
    service, recorder = services()
    ask(service, "RelativeMove", '<Translation><PanTilt x="0" y="0.2"/></Translation>')
    assert recorder.absolute[0].tilt < 13000, "ONVIF up must move toward the tilt minimum"


def test_goto_preset_reaches_the_controller() -> None:
    camera = a_camera()
    camera.presets[4] = Preset(4, "gate", Position())
    service, recorder = services(camera)
    ask(service, "GotoPreset", "<PresetToken>4</PresetToken>")
    assert recorder.preset_gotos == [(4, 1000)]


def test_goto_preset_rejects_unknown_token() -> None:
    service, recorder = services()
    body = ask(service, "GotoPreset", "<PresetToken>99</PresetToken>")
    assert "ter:NoToken" in body
    assert recorder.preset_gotos == []


def test_get_configuration_returns_singular_response_tag() -> None:
    service, _ = services()
    body = ask(service, "GetConfiguration", "<PTZConfigurationToken>PTZConfig</PTZConfigurationToken>")
    assert "tptz:GetConfigurationResponse" in body
    assert "GetConfigurationsResponse" not in body
    assert "tptz:PTZConfiguration" in body
    missing = ask(service, "GetConfiguration", "<PTZConfigurationToken>nope</PTZConfigurationToken>")
    assert "ter:NoConfig" in missing


def test_goto_preset_honors_the_requested_speed() -> None:
    camera = a_camera()
    camera.presets[4] = Preset(4, "gate", Position())
    service, recorder = services(camera)
    service.backend.max_speed = 500
    body = "<PresetToken>4</PresetToken><Speed><PanTilt x=\"1.0\" y=\"0\"/></Speed>"
    assert "GotoPresetResponse" in ask(service, "GotoPreset", body)
    assert recorder.preset_gotos == [(4, 500)]
    slow = "<PresetToken>4</PresetToken><Speed><Zoom x=\"0.0\"/></Speed>"
    ask(service, "GotoPreset", slow)
    assert recorder.preset_gotos[-1] == (4, 1)


def test_non_numeric_preset_token_is_a_fault() -> None:
    service, _ = services()
    assert "s:Fault" in ask(service, "GotoPreset", "<PresetToken>front-door</PresetToken>")


def test_set_preset_returns_the_token_it_assigned() -> None:
    service, _ = services()
    body = ask(service, "SetPreset", "<PresetName>gate</PresetName>")
    assert text_of(body, "PresetToken") == "7"


def test_remove_preset_reaches_the_controller() -> None:
    service, recorder = services()
    ask(service, "RemovePreset", "<PresetToken>2</PresetToken>")
    assert recorder.presets_gone == [2]


# ------------------------------------------------------------------------ events


def test_subscription_reference_carries_its_own_identifier() -> None:
    service, _ = services()
    body = ask(service, "CreatePullPointSubscription")
    address = text_of(body, "Address")
    assert address is not None and "?sub=" in address
    identifier = address.partition("?sub=")[2]
    assert len(identifier) >= 16, "subscription ids are unguessable"
    assert service.subscriptions.count == 1


def test_motion_events_reach_a_subscriber_and_are_drained_once() -> None:
    service, _ = services()
    identifier = subscription_id(ask(service, "CreatePullPointSubscription"))
    camera = a_camera()
    service.subscriptions.publish(onvif.motion_event(camera, active=True))
    body = service.pull_messages(identifier)
    assert onvif.MOTION_TOPIC in body
    assert 'Value="true"' in body
    assert "NotificationMessage" not in service.pull_messages(identifier), "events are pulled once"


def test_unsubscribe_forgets_the_subscription() -> None:
    service, _ = services()
    ask(service, "CreatePullPointSubscription")
    ask(service, "Unsubscribe")
    assert service.subscriptions.count == 0


def test_event_properties_advertise_the_motion_topic() -> None:
    service, _ = services()
    assert "CellMotionDetector" in ask(service, "GetEventProperties")


def test_a_slow_subscriber_backlog_is_bounded() -> None:
    subscriptions = onvif.Subscriptions()
    identifier = subscriptions.create()
    assert identifier is not None
    camera = a_camera()
    for _ in range(onvif.Subscriptions.DEPTH * 2):
        subscriptions.publish(onvif.motion_event(camera, active=True))
    assert len(subscriptions.pull(identifier, limit=1000)) == onvif.Subscriptions.DEPTH


# -------------------------------------------------------------------- over HTTP


def test_a_real_client_can_talk_soap_to_us() -> None:
    service, recorder = services()
    service.snapshots.min_interval = 0.0
    server = onvif.OnvifServer(service, port=0)
    server.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        payload = onvif.envelope(
            '<tds:GetDeviceInformation xmlns:tds="http://www.onvif.org/ver10/device/wsdl"/>'
        )
        connection.request("POST", onvif.DEVICE_PATH, body=payload.encode(),
                           headers={"Content-Type": "application/soap+xml"})
        response = connection.getresponse()
        body = response.read().decode()
        assert response.status == 200
        assert "UVC G5 PTZ" in body

        # The snapshot URI we advertise must actually serve an image.
        connection.request("GET", f"{onvif.SNAPSHOT_PATH}video1")
        image = connection.getresponse()
        assert image.status == 200 and image.read() == b"\xff\xd8jpeg"

        recorder.image = None
        connection.request("GET", f"{onvif.SNAPSHOT_PATH}video1")
        unavailable = connection.getresponse()
        unavailable.read()
        assert unavailable.status == 503, "no image is a 503, not an empty JPEG"
        connection.close()
    finally:
        server.stop()


def test_pull_messages_uses_the_subscription_on_the_url() -> None:
    service, _ = services()
    server = onvif.OnvifServer(service, port=0)
    server.start()
    try:
        identifier = subscription_id(ask(service, "CreatePullPointSubscription"))
        service.subscriptions.publish(onvif.motion_event(a_camera(), active=True))
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        payload = onvif.envelope(
            '<tev:PullMessages xmlns:tev="http://www.onvif.org/ver10/events/wsdl">'
            "<tev:Timeout>PT1S</tev:Timeout><tev:MessageLimit>10</tev:MessageLimit>"
            "</tev:PullMessages>"
        )
        connection.request("POST", f"{onvif.EVENTS_PATH}?sub={identifier}", body=payload.encode())
        body = connection.getresponse().read().decode()
        assert onvif.MOTION_TOPIC in body
        connection.close()
    finally:
        server.stop()



def test_capabilities_are_in_the_onvif_schema_order() -> None:
    """ONVIF Capabilities is a strict sequence (Device, Events, Imaging, Media,
    PTZ). A real client validating against the WSDL drops anything out of order —
    which is how Home Assistant silently lost the Events service and its motion
    sensors. Hand-formed SOAP tests miss this; this pins the order."""
    service, _ = services()
    body = ask(service, "GetCapabilities")
    order = [body.index(f"<tt:{name}>") for name in ("Device", "Events", "Imaging", "Media", "PTZ")]
    assert order == sorted(order), "capabilities must follow the ONVIF schema sequence"


def test_control_step_validates_axis_and_direction() -> None:
    service, _ = services()
    status, result = service.control_step({"axis": "pan", "direction": 2})
    assert status == HTTPStatus.BAD_REQUEST
    assert "invalid" in cast(str, result["error"])
    status, _ = service.control_step({"axis": "pan"})
    assert status == HTTPStatus.BAD_REQUEST


def test_control_step_rejects_non_integer_step() -> None:
    service, _ = services()
    status, result = service.control_step({"axis": "pan", "direction": 1, "step": "4"})
    assert status == HTTPStatus.BAD_REQUEST
    assert result["error"]
    status, result = service.control_step({"axis": "pan", "direction": 1, "step": 4.5})
    assert status == HTTPStatus.BAD_REQUEST
    assert result["error"]


def test_control_step_clamps_and_moves_a_small_target() -> None:
    service, recorder = services()
    backend = service.backend
    backend.move_relative = recorder._move
    status, result = service.control_step({"axis": "pan", "direction": 1})
    assert status == HTTPStatus.OK
    assert result["ok"] is True
    assert recorder.absolute[-1].pan == 19400  # 4% of the 35,000-step range


def test_control_step_tilt_up_decreases_g5_raw_tilt() -> None:
    service, recorder = services()
    service.backend.move_relative = recorder._move
    status, _ = service.control_step({"axis": "tilt", "direction": 1, "step": 4})
    assert status == HTTPStatus.OK
    assert recorder.absolute[-1].tilt == 12600


def test_control_step_reports_unavailable_or_busy_move() -> None:
    service, recorder = services()
    service.backend.move_relative = lambda _position, _speed: False
    service.backend.move_refusal = lambda: "PTZ channel unavailable"
    status, result = service.control_step({"axis": "zoom", "direction": 1})
    assert status == HTTPStatus.CONFLICT
    assert result["error"] == "PTZ channel unavailable"
    assert recorder.camera is not None
    recorder.camera.motion.activity = 1
    service.backend.move_refusal = lambda: "the camera is already moving"
    status, result = service.control_step({"axis": "zoom", "direction": -1})
    assert status == HTTPStatus.CONFLICT
    assert result["error"] == "the camera is already moving"


def test_control_home_rejects_busy_camera_and_replaces_existing_token() -> None:
    service, recorder = services()
    assert recorder.camera is not None
    recorder.camera.presets[3] = Preset(3, "Home", Position(pan=1, tilt=2, zoom=3))
    current = recorder.camera.motion.position
    assert recorder.camera.motion.begin(
        Position(
            pan=current.pan + 10,
            tilt=current.tilt,
            zoom=current.zoom,
            focus=current.focus,
        )
    )
    status, result = service.control_home()
    assert status == HTTPStatus.CONFLICT
    assert "movement" in cast(str, result["error"])
    recorder.camera.motion.cancel()
    status, result = service.control_home()
    assert status == HTTPStatus.OK
    assert result["token"] == 3
    assert result["updated"] is True
    assert result["message"] == "Home position updated"
    assert recorder.camera.presets[3].name == "home"


def test_control_home_creates_home_when_missing() -> None:
    service, recorder = services()
    assert recorder.camera is not None
    status, result = service.control_home()
    assert status == HTTPStatus.OK
    assert result["token"] == 7
    assert result["updated"] is False
    assert result["message"] == "Home position saved"
    assert recorder.camera.presets[7].name == "home"


def test_control_step_honors_custom_step_and_control_zoom_bounds() -> None:
    service, recorder = services()
    service.backend.move_relative = recorder._move
    status, _ = service.control_step({"axis": "pan", "direction": 1, "step": 20})
    assert status == HTTPStatus.OK
    assert recorder.absolute[-1].pan == 25000
    service.backend.move_absolute = recorder._move
    status, _ = service.control_zoom({"percent": 0})
    assert status == HTTPStatus.OK
    assert recorder.absolute[-1].zoom == 0
    status, _ = service.control_zoom({"percent": 100})
    assert status == HTTPStatus.OK
    assert recorder.absolute[-1].zoom == 730
    status, _ = service.control_zoom({"percent": 101})
    assert status == HTTPStatus.BAD_REQUEST


class _PreviewProcess:
    def __init__(self) -> None:
        self.stdout = io.BytesIO(
            b"\xff\xd8preview\xff\xd9\xff\xd8second\xff\xd9"
        )
        self.terminated = False

    def poll(self) -> None:
        return None

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        self.terminated = True


def test_preview_streams_an_adopted_known_track(monkeypatch: pytest.MonkeyPatch) -> None:
    service, recorder = services()
    process = _PreviewProcess()
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: process)
    server = onvif.OnvifServer(service, port=0)
    server.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        connection.request("GET", f"{onvif.PREVIEW_PATH}video1")
        response = connection.getresponse()
        assert response.status == HTTPStatus.OK
        assert response.getheader("Content-Type") == "multipart/x-mixed-replace; boundary=ffmpeg"
        assert response.getheader("X-Accel-Buffering") == "no"
        assert response.getheader("Connection") == "close"
        assert response.getheader("X-Content-Type-Options") == "nosniff"
        assert b"image/jpeg" in response.read(64)
        connection.close()

        assert recorder.camera is not None
        recorder.camera.adopted = False
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        connection.request("GET", f"{onvif.PREVIEW_PATH}video1")
        response = connection.getresponse()
        assert response.status == HTTPStatus.NOT_FOUND
        response.read()
        connection.close()
    finally:
        server.stop()


def session_cookie_header(headers: list[tuple[str, str]]) -> str:
    return next(value for name, value in headers
                if name.lower() == "set-cookie" and value.startswith(f"{onvif.SESSION_COOKIE}="))


def test_admin_panel_requires_login_and_csrf_when_configured() -> None:
    recorder = Recorder(a_camera())
    auth = onvif.AdminAuth(onvif.AdminAuth.hash_password("correct horse"))
    service = onvif.Services(recorder.backend(), host="127.0.0.1", port=8000, auth=auth)
    server = onvif.OnvifServer(service, port=0)
    server.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        connection.request("GET", onvif.LEGACY_PATH)
        response = connection.getresponse()
        assert response.status == 303
        response.read()
        connection.request("GET", onvif.LOGS_API_PATH)
        response = connection.getresponse()
        assert response.status == 303
        response.read()
        connection.request("POST", "/login", body="password=correct+horse",
                           headers={"Content-Type": "application/x-www-form-urlencoded"})
        response = connection.getresponse()
        assert response.status == 303
        cookies = response.getheaders()
        response.read()
        cookie = "; ".join(value for name, value in cookies if name.lower() == "set-cookie")
        session_cookie = next(value.split(";", 1)[0] for name, value in cookies
                              if name.lower() == "set-cookie" and value.startswith(f"{onvif.SESSION_COOKIE}="))
        connection.request("GET", f"{onvif.LOGS_API_PATH}?limit=10&level=WARNING",
                           headers={"Cookie": session_cookie})
        response = connection.getresponse()
        assert response.status == HTTPStatus.OK
        logs = response.read().decode()
        assert '"entries"' in logs and '"warnings"' in logs and '"errors"' in logs
        connection.request("POST", onvif.CONTROL_STEP_PATH, body="{}",
                           headers={"Content-Type": "application/json", "Cookie": session_cookie})
        response = connection.getresponse()
        assert response.status == 403
        response.read()
        assert not any(value.startswith("osprey_csrf=") for name, value in cookies
                       if name.lower() == "set-cookie")
        assert "HttpOnly" in session_cookie_header(cookies) and "SameSite=Strict" in session_cookie_header(cookies)
        # A cookie alone is not a CSRF token: the header is mandatory.
        connection.request("POST", onvif.CONTROL_STEP_PATH, body='{"axis":"pan","direction":1}',
                           headers={"Content-Type": "application/json",
                                    "Cookie": f"{session_cookie}; osprey_csrf=whatever"})
        response = connection.getresponse()
        assert response.status == 403
        response.read()
        connection.request("GET", "/api/v1/session", headers={"Cookie": session_cookie})
        response = connection.getresponse()
        csrf = json.loads(response.read())["csrf"]
        connection.request("POST", onvif.CONTROL_STEP_PATH, body='{"axis":"pan","direction":1}',
                           headers={"Content-Type": "application/json", "Cookie": cookie,
                                    "X-CSRF-Token": csrf})
        response = connection.getresponse()
        assert response.status in (200, 409)
        response.read()
        connection.close()
    finally:
        server.stop()


def test_camera_registry_requires_adopted_canonical_ids_and_scopes_routes() -> None:
    first, _ = services()
    registry = onvif.CameraRegistry(first)
    identifier = registry.ids()[0]
    assert identifier.startswith("g5-ptz-")
    assert registry.get(identifier) is first
    assert registry.get("missing") is None
    unadopted, _ = services()
    camera = unadopted.backend.camera()
    assert camera is not None
    camera.adopted = False
    with pytest.raises(ValueError, match="unadopted"):
        registry.register(unadopted)


def test_two_camera_dashboard_and_frigate_api_are_selection_scoped() -> None:
    first, _ = services()
    second, _ = services()
    second_camera = second.backend.camera()
    assert second_camera is not None
    second_camera.mac = "02:00:00:00:00:02"
    first.frigate_url = "http://frigate-one:5000"
    second.frigate_url = "http://frigate-two:5000"
    registry = onvif.CameraRegistry(first)
    second_id = registry.register(second)
    server = onvif.OnvifServer(first, port=0, registry=registry)
    server.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        connection.request("GET", f"/cameras/{second_id}/status")
        response = connection.getresponse()
        page = response.read().decode()
        assert response.status == 200
        assert "frigate-two:5000" in page and "frigate-one:5000" not in page
        connection.request("GET", f"/cameras/{second_id}/api/frigate")
        response = connection.getresponse()
        assert response.status == 200
        assert response.read() == b'{"base_url": "http://frigate-two:5000", "configured": true}'
        connection.request("GET", "/cameras/unknown/status")
        response = connection.getresponse()
        assert response.status == 404
        response.read()
        connection.close()
    finally:
        server.stop()


def test_preview_is_shared_by_many_viewers_with_one_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[int] = []

    class Live:
        """An FFmpeg that keeps running until it is stopped."""

        def __init__(self) -> None:
            read, write = os.pipe()
            self.stdout = os.fdopen(read, "rb", buffering=0)
            self.write = write
            self.stopped = False

        def poll(self) -> int | None:
            return 0 if self.stopped else None

        def terminate(self) -> None:
            if not self.stopped:
                self.stopped = True
                os.close(self.write)

        def wait(self, timeout: float | None = None) -> int:
            return 0

        kill = terminate

    def spawn(*_a: object, **_k: object) -> Live:
        started.append(1)
        return Live()

    monkeypatch.setattr(subprocess, "Popen", spawn)
    from osprey.preview import PreviewHub
    hub = PreviewHub(set(), max_viewers=2)
    first, second = hub.join("c/video1", ["ffmpeg"]), hub.join("c/video1", ["ffmpeg"])
    assert first is not None and second is not None and len(started) == 1
    assert hub.join("c/video1", ["ffmpeg"]) is None  # full
    process: Any = next(iter(hub.processes))
    os.write(process.write, b"\xff\xd8one\xff\xd9")
    assert first.next(2) == b"\xff\xd8one\xff\xd9" and second.next(2) == b"\xff\xd8one\xff\xd9"
    first.leave()
    assert not process.stopped
    second.leave()
    assert process.stopped and not hub.processes


def test_preview_malformed_uri_is_refused_cleanly() -> None:
    service, _ = services()
    service.backend.stream_uri = lambda _token: "rtsp://camera:not-a-port/video1"
    server = onvif.OnvifServer(service, port=0)
    server.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=2)
        connection.request("GET", f"{onvif.PREVIEW_PATH}video1")
        assert connection.getresponse().status == HTTPStatus.SERVICE_UNAVAILABLE
        connection.close()
        assert not server.previews.feeds
    finally:
        server.stop()


def test_preview_shutdown_kills_stuck_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    class StuckProcess:
        def __init__(self) -> None:
            self.terminated = False
            self.killed = False
            self.waits = 0

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            self.waits += 1
            if not self.killed:
                raise subprocess.TimeoutExpired("ffmpeg", timeout or 0.0)
            return 0

        def kill(self) -> None:
            self.killed = True

    process = StuckProcess()
    server = onvif.OnvifServer(services()[0], port=0)
    server._preview_processes.add(process)  # type: ignore[arg-type]
    monkeypatch.setattr(server, "shutdown", lambda: None)
    try:
        server.stop()
        assert process.terminated and process.killed
    finally:
        server.server_close()


def test_control_codec_validates_track_and_codec() -> None:
    service, _ = services()
    status, _ = service.control_codec({"track": "video1", "codec": "vp9"})
    assert status == HTTPStatus.BAD_REQUEST
    status, _ = service.control_codec({"track": "missing", "codec": "h264"})
    assert status == HTTPStatus.NOT_FOUND


def test_control_preset_saves_by_name_and_goes_to_known_name() -> None:
    service, recorder = services()
    assert recorder.camera is not None
    recorder.camera.presets[4] = Preset(4, "Gate", Position())
    service.backend.set_preset = recorder._set_preset
    service.backend.goto_preset = recorder._goto
    status, result = service.control_preset({"action": "save", "name": "gate"})
    assert status == HTTPStatus.OK
    assert result["token"] == 4
    status, result = service.control_preset({"action": "goto", "name": "GATE"})
    assert status == HTTPStatus.OK
    assert recorder.preset_gotos[-1] == (4, 1000)
    assert result["name"] == "Gate"


def test_control_preset_rejects_unknown_or_invalid_names() -> None:
    service, _ = services()
    status, _ = service.control_preset({"action": "goto", "name": "missing"})
    assert status == HTTPStatus.NOT_FOUND
    status, _ = service.control_preset({"action": "save", "name": " "})
    assert status == HTTPStatus.BAD_REQUEST


def test_control_http_requires_json_and_rejects_malformed_payload() -> None:
    service, _ = services()
    server = onvif.OnvifServer(service, port=0)
    server.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        connection.request("POST", onvif.CONTROL_STEP_PATH, body=b"{}", headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        assert response.status == HTTPStatus.FORBIDDEN  # no X-CSRF-Token, even without a password
        response.read()
        principal = service.auth.principal("")
        assert principal is not None
        token = principal[1]
        connection.request("POST", onvif.CONTROL_STEP_PATH, body=b"{}",
                           headers={"Content-Type": "text/plain", "X-CSRF-Token": token})
        response = connection.getresponse()
        assert response.status == HTTPStatus.UNSUPPORTED_MEDIA_TYPE
        response.read()
        connection.request("POST", onvif.CONTROL_STEP_PATH, body=b"{bad",
                           headers={"Content-Type": "application/json", "X-CSRF-Token": token})
        response = connection.getresponse()
        assert response.status == HTTPStatus.BAD_REQUEST
        response.read()
        connection.close()
    finally:
        server.stop()


def test_soap_request_body_is_bounded_before_parsing() -> None:
    service, _ = services()
    server = onvif.OnvifServer(service, port=0)
    server.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        body = b"<" * (onvif.MAX_SOAP_REQUEST_BYTES + 1)
        connection.request(
            "POST",
            onvif.DEVICE_PATH,
            body=body,
            headers={"Content-Type": "application/soap+xml"},
        )
        response = connection.getresponse()
        assert response.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        response.read()
        connection.close()
    finally:
        server.stop()


def test_oversized_request_from_a_stalled_client_still_gets_413(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that announces a large body and never sends it is still answered."""
    monkeypatch.setattr(onvif, "DISCARD_TIMEOUT_SEC", 0.2)
    service, _ = services()
    server = onvif.OnvifServer(service, port=0)
    server.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        connection.putrequest("POST", onvif.DEVICE_PATH)
        connection.putheader("Content-Type", "application/soap+xml")
        connection.putheader("Content-Length", str(onvif.MAX_SOAP_REQUEST_BYTES + 1))
        connection.endheaders()
        response = connection.getresponse()
        assert response.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        response.read()
        connection.close()
    finally:
        server.stop()


def test_normalised_mapping_is_linear_and_sign_correct_for_inverted_axis() -> None:
    from osprey.model import AxisRange

    plain = AxisRange(0, 1000)
    inverted = AxisRange(0, 1000, invert=True)

    # Linear across the span: the midpoint is zero and each 1/4 step is 0.5 units.
    assert plain.from_normalised(0.0) == 500
    assert plain.from_normalised(0.5) == 750
    assert plain.from_normalised(-0.5) == 250
    # Inverted axes flip the sign of the ONVIF vector, not the endpoints.
    assert inverted.from_normalised(0.5) == 250
    assert inverted.from_normalised(-1.0) == 1000

    for value in (-1.0, -0.25, 0.0, 0.25, 1.0):
        for axis in (plain, inverted):
            motor = axis.from_normalised(value)
            assert abs(axis.to_normalised(motor) - value) <= 1.0 / 1000 + 1e-9


# ------------------------------------------------------------- ONVIF Speed


def _absolute_with_speed(x: str, y: str = "0", zoom: str | None = None) -> str:
    speed = f'<tt:PanTilt x="{x}" y="{y}"/>'
    if zoom is not None:
        speed += f'<tt:Zoom x="{zoom}"/>'
    return f'<Position><PanTilt x="0" y="0"/></Position><Speed>{speed}</Speed>'


def test_absolute_move_without_speed_runs_at_the_full_profile_speed() -> None:
    service, recorder = services()
    assert "AbsoluteMoveResponse" in ask(service, "AbsoluteMove", '<Position><PanTilt x="0" y="0"/></Position>')
    assert recorder.speeds == [1000]


def test_continuous_move_without_a_speed_element_runs_at_full_speed() -> None:
    service, recorder = services()
    service.backend.move_relative = recorder._move
    body = '<Velocity><PanTilt x="0.5" y="0"/></Velocity>'
    assert "ContinuousMoveResponse" in ask(service, "ContinuousMove", body)
    assert recorder.speeds == [1000]


def test_speed_maps_linearly_onto_the_configured_ceiling() -> None:
    service, recorder = services()
    service.backend.max_speed = 500
    service.backend.move_absolute = recorder._move
    # 1 + round(x * 499): the zero end is the slowest step and 1.0 is the ceiling.
    for value, expected in (("0", 1), ("1.0", 500), ("0.5", 251)):
        assert "AbsoluteMoveResponse" in ask(service, "AbsoluteMove", _absolute_with_speed(value))
        assert recorder.speeds[-1] == expected


def test_the_largest_speed_component_sets_the_single_camera_speed() -> None:
    service, recorder = services()
    service.backend.move_absolute = recorder._move
    body = _absolute_with_speed("0.1", y="0.9", zoom="0.3")
    ask(service, "AbsoluteMove", body)
    assert recorder.speeds[-1] == 1 + round(0.9 * 999)


def test_a_zoom_velocity_in_the_speed_element_does_not_move_the_zoom() -> None:
    """A speed is a velocity, not a target: it must not answer for the zoom."""
    service, recorder = services()
    body = (
        '<Position><PanTilt x="0" y="0"/></Position>'
        '<Speed><PanTilt x="0.5" y="0.5"/><Zoom x="0.3"/></Speed>'
    )
    ask(service, "AbsoluteMove", body)
    assert recorder.absolute[0].zoom == 365, "the zoom target comes from the position only"


def test_a_zoom_velocity_in_the_speed_element_does_not_move_the_zoom_relatively() -> None:
    service, recorder = services()
    body = (
        '<Translation><PanTilt x="0.1" y="0"/></Translation>'
        '<Speed><PanTilt x="0.5" y="0.5"/><Zoom x="0.3"/></Speed>'
    )
    ask(service, "RelativeMove", body)
    moved = recorder.absolute[0]
    assert moved.zoom == 365, "a relative move with no zoom target holds the zoom"
    span = PAN_RANGE.maximum - PAN_RANGE.minimum
    assert moved.pan == round(18000 + 0.1 * span / 2)


def test_a_pan_velocity_does_not_pan_when_the_translation_omits_pan_tilt() -> None:
    service, recorder = services()
    body = (
        '<Translation><Zoom x="0.2"/></Translation>'
        '<Speed><PanTilt x="0.9" y="0.9"/></Speed>'
    )
    ask(service, "RelativeMove", body)
    moved = recorder.absolute[0]
    assert moved.pan == 18000, "the pan comes from the translation only"
    assert moved.zoom == 365 + round(0.2 * (ZOOM_RANGE.maximum - ZOOM_RANGE.minimum))


def test_the_translation_space_comes_from_the_translation_not_the_speed() -> None:
    """A FOV space in the speed element must not turn a plain move into a FOV move."""
    service, recorder = services()
    body = (
        '<Translation><Zoom x="0.2"/></Translation>'
        f'<Speed><PanTilt x="0.5" y="0.5" space="{onvif.FOV_TRANSLATION_SPACE}"/></Speed>'
    )
    body_out = ask(service, "RelativeMove", body)
    assert "RelativeMoveResponse" in body_out
    moved = recorder.absolute[0]
    assert moved.pan == 18000
    assert moved.zoom == 365 + round(0.2 * (ZOOM_RANGE.maximum - ZOOM_RANGE.minimum))


def test_a_continuous_move_reads_its_target_from_the_velocity() -> None:
    service, recorder = services()
    body = '<Velocity><Zoom x="0.2"/></Velocity>'
    assert "ContinuousMoveResponse" in ask(service, "ContinuousMove", body)
    moved = recorder.absolute[0]
    assert moved.pan == 18000, "a velocity with no pan tilt holds the pan"
    assert moved.zoom > 365


def test_out_of_range_speed_is_clamped_to_the_scale() -> None:
    service, recorder = services()
    service.backend.move_absolute = recorder._move
    ask(service, "AbsoluteMove", _absolute_with_speed("7.5"))
    assert recorder.speeds[-1] == 1000
    ask(service, "AbsoluteMove", _absolute_with_speed("-2.0"))
    assert recorder.speeds[-1] == 1000
    ask(service, "AbsoluteMove", _absolute_with_speed("-0.0"))
    assert recorder.speeds[-1] == 1


def test_relative_move_honors_speed() -> None:
    service, recorder = services()
    service.backend.move_relative = recorder._move
    body = '<Translation><PanTilt x="0.2" y="0"/></Translation><Speed><PanTilt x="0.5" y="0"/></Speed>'
    assert "RelativeMoveResponse" in ask(service, "RelativeMove", body)
    assert recorder.speeds == [501]


def test_non_numeric_speed_is_a_fault_and_moves_nothing() -> None:
    service, recorder = services()
    service.backend.move_absolute = recorder._move
    assert "s:Fault" in ask(service, "AbsoluteMove", _absolute_with_speed("fast"))
    assert recorder.absolute == [] and recorder.speeds == []


def test_ui_steps_and_zoom_use_the_configured_ceiling() -> None:
    service, recorder = services()
    service.backend.max_speed = 600
    service.backend.move_relative = recorder._move
    service.backend.move_absolute = recorder._move
    assert service.control_step({"axis": "pan", "direction": 1})[0] == HTTPStatus.OK
    assert recorder.speeds[-1] == 600
    assert service.control_zoom({"percent": 50})[0] == HTTPStatus.OK
    assert recorder.speeds[-1] == 600


def test_speed_space_is_advertised_as_the_generic_normalised_range() -> None:
    # The advertised range stays 0..1 (ONVIF GenericSpeedSpace) and 1.0 is the
    # configured ceiling, so the advertised space and the mapping agree.
    service, _ = services()
    body = ask(service, "GetConfigurationOptions")
    assert (
        "PanTiltSpaces/GenericSpeedSpace</tt:URI>"
        "<tt:XRange><tt:Min>0.0</tt:Min><tt:Max>1.0</tt:Max></tt:XRange>" in body
    )



def test_speed_mapping_helpers_bound_the_scale() -> None:
    from osprey import ptz

    assert ptz.speed_from_normalised(0.0, 1000) == 1
    assert ptz.speed_from_normalised(1.0, 1000) == 1000
    assert ptz.speed_from_normalised(2.0, 1000) == 1000
    assert ptz.speed_from_normalised(-1.0, 1000) == 1
    assert ptz.speed_from_normalised(1.0, 1) == 1
    assert ptz.validate_max_speed(10000) == 10000
    with pytest.raises(ValueError):
        ptz.validate_max_speed(0)


def test_non_finite_ptz_inputs_are_rejected() -> None:
    from osprey import ptz
    from osprey.model import AxisRange

    axis = AxisRange(0, 1000)
    with pytest.raises(ValueError):
        axis.from_normalised(float("nan"))
    with pytest.raises(ValueError):
        ptz.speed_from_normalised(float("nan"), 1000)
    call = onvif.parse_call(
        b'<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
        b'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" xmlns:tt="http://www.onvif.org/ver10/schema">'
        b'<s:Body><tptz:AbsoluteMove><tptz:Position><tt:PanTilt x="NaN" y="0"/></tptz:Position>'
        b'<tptz:Speed><tt:PanTilt x="NaN" y="0"/></tptz:Speed></tptz:AbsoluteMove></s:Body></s:Envelope>'
    )
    assert call is not None
    assert call.vector_in("Position", "PanTilt") is None
    svc = onvif.Services(onvif.Backend(camera=lambda: None, stream_uri=str, snapshot_uri=str), host="127.0.0.1")
    with pytest.raises(ValueError):
        svc._requested_speed(call)


def test_snapshot_token_allows_dot_in_username() -> None:
    from osprey.principals import ROLE_MEDIA, Principal, UserDirectory

    directory = UserDirectory((Principal("cam.viewer", "pw", frozenset({ROLE_MEDIA})),))
    auth = onvif.OnvifAuth(users=directory)
    svc = onvif.Services(onvif.Backend(camera=lambda: None, stream_uri=str, snapshot_uri=str), host="127.0.0.1", onvif_auth=auth)
    tok = svc.snapshot_token("cam.viewer", "video1")
    principal = svc._snapshot_token_principal(tok, "video1")
    assert principal is not None and principal.username == "cam.viewer"
    assert svc._snapshot_token_principal("nodot", "video1") is None


def test_onvif_auth_handles_out_of_range_created_timestamp() -> None:
    import base64

    auth = onvif.OnvifAuth("admin", "secret")
    nonce = base64.b64encode(b"0123456789abcdef").decode()
    digest = base64.b64encode(b"\x00" * 20).decode()
    xml = (
        f'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
        f'xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd" '
        f'xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
        f'<s:Header><wsse:Security><wsse:UsernameToken><wsse:Username>admin</wsse:Username>'
        f'<wsse:Password>{digest}</wsse:Password><wsse:Nonce>{nonce}</wsse:Nonce>'
        f'<wsu:Created>0001-01-01T00:00:00Z</wsu:Created></wsse:UsernameToken></wsse:Security></s:Header>'
        f'<s:Body/></s:Envelope>'
    ).encode()
    res = auth.authenticate(xml)
    assert not res.ok
