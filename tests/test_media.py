"""Media ingest, from bitstream parsing up to a real socket. No camera.

The fixtures build `extendedFlv` by hand — 20 bytes between tags, flags 0x07,
HEVC under codec id 8 — so the tests fail if any of those assumptions drift.
"""

from __future__ import annotations

import socket
import time

from unifiwire import flv
from unifiwire import hevc
from osprey import media

VPS = bytes([0x40, 0x01, 0x0C, 0x01])
SPS = bytes([0x42, 0x01, 0x01, 0x60])
PPS = bytes([0x44, 0x01, 0xC0])
IDR = bytes([0x26, 0x01, 0xAA, 0xBB])  # nal_type 19, an IRAP
SLICE = bytes([0x02, 0x01, 0xCC])  # nal_type 1, a trailing picture

AAC_ASC = bytes([0x14, 0x08])  # AAC-LC, 16 kHz, mono
AAC_FRAME = bytes([0x21, 0x00, 0x03])


def hvcc(length_size: int = 4) -> bytes:
    record = bytearray(hevc.HVCC_FIXED_LEN)
    record[0] = 1
    record[21] = 0xFC | (length_size - 1)
    record.append(3)  # three arrays
    for nal_type, unit in ((hevc.NAL_VPS, VPS), (hevc.NAL_SPS, SPS), (hevc.NAL_PPS, PPS)):
        record.append(nal_type)
        record += (1).to_bytes(2, "big")
        record += len(unit).to_bytes(2, "big")
        record += unit
    return bytes(record)


def video_body(frame_type: int, packet_type: int, payload: bytes) -> bytes:
    head = bytes([(frame_type << 4) | flv.CODEC_H265, packet_type, 0, 0, 0])
    return head + payload


def length_prefixed(*units: bytes, length_size: int = 4) -> bytes:
    return b"".join(len(u).to_bytes(length_size, "big") + u for u in units)


def audio_body(packet_type: int, payload: bytes) -> bytes:
    return bytes([(hevc.SOUND_FORMAT_AAC << 4) | 0x0C, packet_type]) + payload


def script_body(name: str) -> bytes:
    encoded = name.encode()
    return (
        b"\x02\x00\x0aonMetaData"
        + b"\x00\x0astreamName\x02"
        + len(encoded).to_bytes(2, "big")
        + encoded
    )


def tag_bytes(kind: flv.TagType, timestamp: int, body: bytes) -> bytes:
    out = bytearray()
    out.append(int(kind))
    out += len(body).to_bytes(3, "big")
    out += (timestamp & 0xFFFFFF).to_bytes(3, "big")
    out.append(timestamp >> 24)
    out += b"\x00\x00\x00"  # stream id
    out += body
    out += (flv.TAG_HEADER_LEN + len(body)).to_bytes(flv.PREV_SIZE_LEN, "big")
    out += bytes(flv.TRAILER_LEN)  # the wall-clock trailer this container adds
    return bytes(out)


def stream_bytes(name: str = "video1") -> bytes:
    header = flv.SIGNATURE + bytes([0x01, flv.FLAGS_EXTENDED, 0, 0, 0, flv.HEADER_LEN]) + bytes(4)
    return b"".join([
        header,
        tag_bytes(flv.TagType.SCRIPT, 0, script_body(name)),
        tag_bytes(flv.TagType.VIDEO, 0, video_body(flv.FrameType.SEQUENCE_HEADER, hevc.PACKET_SEQUENCE_HEADER, hvcc())),
        tag_bytes(flv.TagType.AUDIO, 0, audio_body(hevc.AAC_SEQUENCE_HEADER, AAC_ASC)),
        tag_bytes(flv.TagType.VIDEO, 40, video_body(flv.FrameType.KEY, hevc.PACKET_NALU, length_prefixed(IDR))),
        tag_bytes(flv.TagType.AUDIO, 45, audio_body(hevc.AAC_RAW, AAC_FRAME)),
        tag_bytes(flv.TagType.VIDEO, 80, video_body(flv.FrameType.INTER, hevc.PACKET_NALU, length_prefixed(SLICE))),
    ])


# --------------------------------------------------------------------- bitstream


def test_parameter_sets_come_out_of_the_hvcc_record() -> None:
    sets = hevc.parse_hvcc(hvcc())
    assert sets.complete
    assert (sets.vps, sets.sps, sets.pps) == (VPS, SPS, PPS)


def test_length_size_is_read_from_the_record() -> None:
    assert hevc.parse_hvcc(hvcc(length_size=2)).length_size == 2
    assert hevc.parse_hvcc(hvcc(length_size=4)).length_size == 4


def test_truncated_record_is_incomplete_rather_than_an_error() -> None:
    sets = hevc.parse_hvcc(hvcc()[:25])
    assert not sets.complete


def test_annex_b_prefixes_every_set() -> None:
    body = hevc.parse_hvcc(hvcc()).as_annex_b()
    assert body.count(b"\x00\x00\x00\x01") == 3
    assert body.endswith(PPS)


def test_nalus_split_and_a_truncated_tail_is_dropped() -> None:
    payload = length_prefixed(IDR, SLICE) + (99).to_bytes(4, "big") + b"\x01\x02"
    assert list(hevc.split_nalus(payload)) == [IDR, SLICE]


def test_nal_type_and_irap_detection() -> None:
    assert hevc.nal_type(IDR) == 19
    assert hevc.is_irap(IDR)
    assert not hevc.is_irap(SLICE)


def test_negative_composition_time_is_signed() -> None:
    body = bytes([0x18, hevc.PACKET_NALU]) + (-1).to_bytes(3, "big", signed=True)
    packet = hevc.video_packet(body)
    assert packet is not None and packet.composition_time == -1


def test_audio_config_reads_sixteen_kilohertz_mono() -> None:
    assert hevc.audio_config(AAC_ASC) == (2, 16000, 1)


def test_non_aac_audio_is_flagged_rather_than_parsed() -> None:
    packet = hevc.audio_packet(bytes([0x22, 0x00]))
    assert packet is not None and not packet.is_aac


# ------------------------------------------------------------------------ stream


def test_stream_is_not_playable_until_the_parameter_sets_arrive() -> None:
    stream = media.Stream(name="video1")
    assert not stream.ready
    body = video_body(flv.FrameType.SEQUENCE_HEADER, hevc.PACKET_SEQUENCE_HEADER, hvcc())
    stream.accept(flv.Tag(flv.TagType.VIDEO, 0, body))
    assert stream.ready


def test_config_tags_produce_no_frame() -> None:
    stream = media.Stream(name="video1")
    body = video_body(flv.FrameType.SEQUENCE_HEADER, hevc.PACKET_SEQUENCE_HEADER, hvcc())
    assert stream.accept(flv.Tag(flv.TagType.VIDEO, 0, body)) is None
    assert stream.frames == 0


def test_video_frames_carry_their_nal_units() -> None:
    stream = media.Stream(name="video1")
    stream.accept(flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc())))
    body = video_body(flv.FrameType.KEY, hevc.PACKET_NALU, length_prefixed(IDR))
    frame = stream.accept(flv.Tag(flv.TagType.VIDEO, 40, body))
    assert isinstance(frame, media.VideoFrame)
    assert frame.units == [IDR]
    assert frame.keyframe
    assert frame.timestamp == 40


def test_bandwidth_reports_a_windowed_rate_and_a_series() -> None:
    stream = media.Stream(name="video1")
    stream.accept(flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc())))
    payload = video_body(flv.FrameType.KEY, hevc.PACKET_NALU, length_prefixed(IDR))
    for timestamp in range(5):
        stream.accept(flv.Tag(flv.TagType.VIDEO, timestamp, payload))
    rate, series = stream.bandwidth()
    assert rate > 0.0, "bytes moved, so the windowed rate must be positive"
    assert len(series) == media.BANDWIDTH_BUCKETS
    assert any(v > 0 for v in series), "recent traffic must land in a bucket"


def test_hub_stats_reports_per_track_telemetry() -> None:
    hub = media.Hub()
    hub.stream("video1").accept(
        flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc()))
    )
    stats = hub.stats()
    assert "video1" in stats
    entry = stats["video1"]
    assert entry["playable"] is True
    assert {"rate_bps", "series", "bytes_in", "frames", "keyframes", "subscribers"} <= set(entry)


def test_two_byte_lengths_are_honoured_once_the_record_says_so() -> None:
    """A wrong length size reads garbage sizes, so this has to come from the hvcC."""
    stream = media.Stream(name="video1")
    stream.accept(
        flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc(length_size=2)))
    )
    body = video_body(flv.FrameType.KEY, hevc.PACKET_NALU, length_prefixed(IDR, length_size=2))
    frame = stream.accept(flv.Tag(flv.TagType.VIDEO, 40, body))
    assert isinstance(frame, media.VideoFrame) and frame.units == [IDR]


def test_audio_config_is_held_and_frames_flow() -> None:
    stream = media.Stream(name="video1")
    stream.accept(flv.Tag(flv.TagType.AUDIO, 0, audio_body(hevc.AAC_SEQUENCE_HEADER, AAC_ASC)))
    assert stream.audio == (2, 16000, 1)
    frame = stream.accept(flv.Tag(flv.TagType.AUDIO, 45, audio_body(hevc.AAC_RAW, AAC_FRAME)))
    assert isinstance(frame, media.AudioFrame) and frame.payload == AAC_FRAME


def test_subscribers_receive_frames() -> None:
    stream = media.Stream(name="video1")
    watcher = stream.subscribe()
    stream.accept(flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc())))
    body = video_body(flv.FrameType.KEY, hevc.PACKET_NALU, length_prefixed(IDR))
    stream.accept(flv.Tag(flv.TagType.VIDEO, 40, body))
    frame = watcher.take(timeout=0.1)
    assert isinstance(frame, media.VideoFrame)
    stream.unsubscribe(watcher)
    assert stream.subscriber_count == 0


def key(ts: int) -> media.VideoFrame:
    return media.VideoFrame(timestamp=ts, units=[IDR], keyframe=True)


def inter(ts: int) -> media.VideoFrame:
    return media.VideoFrame(timestamp=ts, units=[SLICE], keyframe=False)


def test_a_slow_subscriber_drops_rather_than_blocking() -> None:
    """Overflow discards the backlog and resumes at the next keyframe, never mid-GOP."""
    subscriber = media.Subscriber(depth=2)
    for frame in (key(0), inter(1), inter(2), inter(3), key(4), inter(5)):
        subscriber.offer(frame)  # never blocks
    assert subscriber.overflows == 1
    assert subscriber.dropped == 4, "the two queued, then two P-frames until the keyframe"
    taken = [subscriber.take(timeout=0.1) for _ in range(2)]
    assert [f.timestamp for f in taken if f is not None] == [4, 5]
    assert subscriber.take(timeout=0.01) is None


def test_overflow_on_a_keyframe_restarts_from_that_keyframe() -> None:
    subscriber = media.Subscriber(depth=2)
    for frame in (key(0), inter(1), key(2)):
        subscriber.offer(frame)
    first = subscriber.take(timeout=0.1)
    assert first is not None and first.timestamp == 2 and not subscriber.waiting_for_keyframe


def test_the_byte_budget_bounds_a_subscriber_too() -> None:
    subscriber = media.Subscriber(depth=100, max_bytes=10)
    subscriber.offer(key(0))
    subscriber.offer(media.VideoFrame(timestamp=1, units=[bytes(20)], keyframe=False))
    assert subscriber.overflows == 1 and subscriber.waiting_for_keyframe


def test_a_new_rtsp_subscriber_starts_on_a_keyframe() -> None:
    stream = media.Stream(name="video1")
    watcher = stream.subscribe()
    assert watcher.waiting_for_keyframe
    stream.accept(flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc())))
    stream.accept(flv.Tag(flv.TagType.AUDIO, 0, audio_body(hevc.AAC_SEQUENCE_HEADER, AAC_ASC)))
    stream.accept(flv.Tag(flv.TagType.VIDEO, 40, video_body(flv.FrameType.INTER, hevc.PACKET_NALU, length_prefixed(SLICE))))
    stream.accept(flv.Tag(flv.TagType.AUDIO, 45, audio_body(hevc.AAC_RAW, AAC_FRAME)))
    stream.accept(flv.Tag(flv.TagType.VIDEO, 80, video_body(flv.FrameType.KEY, hevc.PACKET_NALU, length_prefixed(IDR))))
    first = watcher.take(timeout=0.1)
    assert isinstance(first, media.VideoFrame) and first.keyframe and first.timestamp == 80
    assert watcher.dropped == 2


# -------------------------------------------------------------- liveness/timeline


def is_live(stream: media.Stream) -> bool:
    return stream.live  # a call, so the checker does not narrow the property


def test_a_track_is_live_only_while_frames_arrive() -> None:
    stream = media.Stream(name="video1")
    stream.accept(flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc())))
    assert stream.ready and not is_live(stream), "parameter sets alone are not a live track"
    stream.accept(flv.Tag(flv.TagType.VIDEO, 40, video_body(flv.FrameType.KEY, hevc.PACKET_NALU, length_prefixed(IDR))))
    assert is_live(stream)
    stream.last_frame_at -= media.STALE_AFTER + 1  # the camera stopped pushing
    assert stream.ready and not is_live(stream)
    age = stream.frame_age()
    assert age is not None and age > media.STALE_AFTER


def video_tag(ts: int, keyframe: bool = True) -> flv.Tag:
    unit = IDR if keyframe else SLICE
    kind = flv.FrameType.KEY if keyframe else flv.FrameType.INTER
    return flv.Tag(flv.TagType.VIDEO, ts, video_body(kind, hevc.PACKET_NALU, length_prefixed(unit)))


def test_timeline_is_continuous_when_the_camera_clock_restarts() -> None:
    stream = media.Stream(name="video1")
    stream.accept(flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc())))
    out = []
    for ts in (500_000, 500_040, 500_080):
        frame = stream.accept(video_tag(ts))
        assert frame is not None
        out.append(frame.timestamp)
    assert out == [500_000, 500_040, 500_080], "no rebase while the clock is sane"
    stream._last_wall -= 2.0  # the reconnect took two seconds
    stream.mark_reconnect()
    after = [stream.accept(video_tag(ts)) for ts in (0, 40)]
    stamps = [f.timestamp for f in after if f is not None]
    assert stream.rebases == 1
    assert 500_080 < stamps[0] <= 500_080 + 2_100, "carries on, advanced by the gap"
    assert stamps[1] - stamps[0] == 40, "and keeps the camera's own spacing after"


def test_a_backward_jump_without_reconnect_is_rebased_too() -> None:
    stream = media.Stream(name="video1")
    first = stream.accept(video_tag(90_000))
    second = stream.accept(video_tag(10))
    assert first is not None and second is not None
    assert second.timestamp > first.timestamp and stream.rebases == 1


def test_a_reconnect_that_keeps_the_camera_clock_is_not_rebased() -> None:
    stream = media.Stream(name="video1")
    stream.accept(video_tag(1000))
    stream._last_wall -= 1.0
    stream.mark_reconnect()
    frame = stream.accept(video_tag(2000))
    assert frame is not None and frame.timestamp == 2000 and stream.rebases == 0


def test_a_new_ingest_connection_marks_a_reconnect() -> None:
    hub = media.Hub()
    list(media.Connection(hub, fallback_name="unused").feed(stream_bytes("video1")))
    stream = hub.get("video1")
    assert stream is not None
    stream._last_wall -= 3.0
    frames = list(media.Connection(hub, fallback_name="unused").feed(stream_bytes("video1")))
    assert stream.rebases == 1
    assert all(f.timestamp > 80 for f in frames), "the replayed clock is moved past the old one"


def audio_tag(ts: int) -> flv.Tag:
    return flv.Tag(flv.TagType.AUDIO, ts, audio_body(hevc.AAC_RAW, AAC_FRAME))


def test_interleaved_audio_lagging_video_does_not_rebase() -> None:
    stream = media.Stream(name="video1")
    stream.accept(flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc())))
    stream.accept(flv.Tag(flv.TagType.AUDIO, 0, audio_body(hevc.AAC_SEQUENCE_HEADER, AAC_ASC)))

    video_out: list[int] = []
    audio_out: list[int] = []
    for i in range(20):
        v_ts = 10_000 + i * 40
        a_ts = v_ts - 1500  # audio lags video by 1500ms (> BACKWARD_TOLERANCE_MS)
        vf = stream.accept(video_tag(v_ts))
        af = stream.accept(audio_tag(a_ts))
        assert vf is not None and af is not None
        video_out.append(vf.timestamp)
        audio_out.append(af.timestamp)

    assert stream.rebases == 0
    assert video_out == [10_000 + i * 40 for i in range(20)]
    assert audio_out == [8_500 + i * 40 for i in range(20)]
    assert stream.position == video_out[-1]


def test_backward_jump_within_video_with_interleaved_audio_rebases_once() -> None:
    stream = media.Stream(name="video1")
    stream.accept(flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc())))
    stream.accept(flv.Tag(flv.TagType.AUDIO, 0, audio_body(hevc.AAC_SEQUENCE_HEADER, AAC_ASC)))

    first_v = stream.accept(video_tag(90_000))
    first_a = stream.accept(audio_tag(89_900))
    assert first_v is not None and first_a is not None

    # Camera clock jumps backward on both tracks; video hits first and rebases once.
    second_v = stream.accept(video_tag(100))
    second_a = stream.accept(audio_tag(140))
    assert second_v is not None and second_a is not None
    assert stream.rebases == 1
    assert second_v.timestamp > first_v.timestamp
    assert second_a.timestamp - second_v.timestamp == 40


def test_backward_jump_within_audio_is_rebased() -> None:
    stream = media.Stream(name="video1")
    stream.accept(flv.Tag(flv.TagType.AUDIO, 0, audio_body(hevc.AAC_SEQUENCE_HEADER, AAC_ASC)))

    first = stream.accept(audio_tag(50_000))
    second = stream.accept(audio_tag(100))
    assert first is not None and second is not None
    assert stream.rebases == 1
    assert second.timestamp > first.timestamp


def test_audio_gap_while_video_continues_does_not_rebase() -> None:
    stream = media.Stream(name="video1")
    stream.accept(flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc())))
    stream.accept(flv.Tag(flv.TagType.AUDIO, 0, audio_body(hevc.AAC_SEQUENCE_HEADER, AAC_ASC)))

    assert stream.accept(video_tag(10_000)) is not None
    assert stream.accept(audio_tag(10_000)) is not None
    # Simulate 6s wall-clock gap on audio while video advances normally across 3 x 2s steps.
    stream._last_wall_by_kind["audio"] -= 6.0
    for step in (12_000, 14_000, 16_000):
        stream._last_wall_by_kind["video"] -= 2.0
        stream._last_wall -= 2.0
        assert stream.accept(video_tag(step)) is not None
    af = stream.accept(audio_tag(16_000))
    assert af is not None
    assert stream.rebases == 0
    assert af.timestamp == 16_000


# -------------------------------------------------------------------- connection


def test_connection_names_the_stream_from_the_metadata_tag() -> None:
    hub = media.Hub()
    connection = media.Connection(hub, fallback_name="fallback")
    frames = list(connection.feed(stream_bytes("video2")))
    assert connection.named and connection.name == "video2"
    assert hub.names() == ["video2"], "the name from the wire wins over the fallback"
    assert len([f for f in frames if isinstance(f, media.VideoFrame)]) == 2


def test_stream_survives_being_fed_one_byte_at_a_time() -> None:
    hub = media.Hub()
    connection = media.Connection(hub, fallback_name="video1")
    payload = stream_bytes()
    frames: list[media.Frame] = []
    for index in range(len(payload)):
        frames.extend(connection.feed(payload[index : index + 1]))
    stream = hub.get("video1")
    assert stream is not None and stream.ready
    assert stream.frames == 2 and stream.keyframes == 1
    assert len(frames) == 3, "two video frames and one audio frame"


def test_unnamed_stream_falls_back_to_the_track_we_armed() -> None:
    hub = media.Hub()
    connection = media.Connection(hub, fallback_name="video1")
    header = flv.SIGNATURE + bytes([0x01, flv.FLAGS_EXTENDED, 0, 0, 0, flv.HEADER_LEN]) + bytes(4)
    body = video_body(flv.FrameType.SEQUENCE_HEADER, hevc.PACKET_SEQUENCE_HEADER, hvcc())
    list(connection.feed(header + tag_bytes(flv.TagType.VIDEO, 0, body)))
    assert hub.names() == ["video1"]


def test_hub_keeps_concurrent_tracks_apart() -> None:
    hub = media.Hub()
    for name in ("video1", "video3"):
        list(media.Connection(hub, fallback_name="unused").feed(stream_bytes(name)))
    assert hub.names() == ["video1", "video3"]
    one, three = hub.get("video1"), hub.get("video3")
    assert one is not None and three is not None
    assert one.frames == three.frames == 2


# ------------------------------------------------------------------ real socket


def test_ingest_server_accepts_a_real_connection() -> None:
    hub = media.Hub()
    server = media.IngestServer(hub, port=0, fallback_name="video1")
    server.start()
    try:
        host, port = server.server_address[0], server.server_address[1]
        assert isinstance(host, str) and isinstance(port, int)
        with socket.create_connection((host, port), timeout=5) as client:
            client.sendall(stream_bytes("video1"))
            deadline = time.time() + 5
            while time.time() < deadline:
                stream = hub.get("video1")
                if stream is not None and stream.frames == 2:
                    break
                time.sleep(0.02)
        stream = hub.get("video1")
        assert stream is not None
        assert stream.ready and stream.frames == 2 and stream.keyframes == 1
        assert stream.audio == (2, 16000, 1)
    finally:
        server.stop()



def real_camera_config_body() -> bytes:
    """A video sequence-header body shaped like a real UVC camera's: FLV byte 0x68,
    packet byte 0x01, then 2-byte-length-prefixed VPS/SPS/PPS — not an hvcC."""
    vps = bytes([0x40, 0x01]) + b"\x0c" * 22
    sps = bytes([0x42, 0x01]) + b"\x60" * 40
    pps = bytes([0x44, 0x01]) + b"\xe0" * 5
    payload = b"".join(len(n).to_bytes(2, "big") + n for n in (vps, sps, pps))
    return bytes([0x68, 0x01]) + payload


def test_a_real_camera_shaped_config_makes_the_stream_ready() -> None:
    """Regression for the RTSP-503: the real camera signals config by frame type
    and packs its sets differently, and Osprey must still become playable."""
    stream = media.Stream(name="video1")
    result = stream.accept(flv.Tag(flv.TagType.VIDEO, 0, real_camera_config_body()))
    assert result is None, "a config tag yields no frame"
    assert stream.ready, "the real camera's parameter sets were not recognised"
    assert stream.parameters.length_size == 4
def test_ingest_allowlist_rejects_unregistered_peer() -> None:
    hub = media.Hub()
    server = media.IngestServer(hub, port=0, allowed_peers={"192.0.2.1"})
    server.start()
    try:
        address = server.server_address
        host = str(address[0])
        port = int(address[1])
        with socket.create_connection((host, port), timeout=5) as client:
            client.sendall(stream_bytes("video1"))
        time.sleep(0.05)
        assert hub.names() == []
    finally:
        server.stop()


def test_gop_cache_replays_current_gop_and_resets_on_keyframe_and_reconnect() -> None:
    stream = media.Stream(name="video1")
    stream.accept(flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc())))
    stream.accept(flv.Tag(flv.TagType.AUDIO, 0, audio_body(hevc.AAC_SEQUENCE_HEADER, AAC_ASC)))

    # First GOP: IDR + P + audio
    stream.accept(video_tag(0, keyframe=True))
    stream.accept(video_tag(40, keyframe=False))
    stream.accept(flv.Tag(flv.TagType.AUDIO, 45, audio_body(hevc.AAC_RAW, AAC_FRAME)))
    assert len(stream.gop_snapshot()) == 3

    # Late joiner with replay_gop=True immediately receives the cached GOP.
    watcher = stream.subscribe(wait_for_keyframe=True, replay_gop=True)
    assert not watcher.waiting_for_keyframe
    assert watcher.peek_timestamp() == 0
    replayed = [watcher.take(timeout=0.05) for _ in range(3)]
    assert [f.timestamp for f in replayed if f is not None] == [0, 40, 45]
    assert isinstance(replayed[0], media.VideoFrame) and replayed[0].keyframe
    assert isinstance(replayed[2], media.AudioFrame)

    # New keyframe resets the cache.
    stream.accept(video_tag(80, keyframe=True))
    snap = stream.gop_snapshot()
    assert len(snap) == 1 and snap[0].timestamp == 80

    # Reconnect clears the cache.
    stream.mark_reconnect()
    assert stream.gop_snapshot() == []

    # Default subscribe(replay_gop=False) still waits for the next keyframe.
    plain = stream.subscribe(wait_for_keyframe=True)
    assert plain.waiting_for_keyframe


def test_gop_cache_clears_on_frame_or_byte_budget_overflow(monkeypatch: object) -> None:
    import pytest

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    monkeypatch.setattr(media, "GOP_CACHE_MAX_FRAMES", 2)
    stream = media.Stream(name="video1")
    stream.accept(flv.Tag(flv.TagType.VIDEO, 0, video_body(6, hevc.PACKET_SEQUENCE_HEADER, hvcc())))
    stream.accept(video_tag(0, keyframe=True))
    stream.accept(video_tag(40, keyframe=False))
    assert len(stream.gop_snapshot()) == 2
    stream.accept(video_tag(80, keyframe=False))
    assert stream.gop_snapshot() == [], "overflowed GOP must be dropped until next keyframe"

    monkeypatch.setattr(media, "GOP_CACHE_MAX_FRAMES", 120)
    monkeypatch.setattr(media, "GOP_CACHE_MAX_BYTES", 2)
    stream.accept(video_tag(120, keyframe=True))
    assert stream.gop_snapshot() == [], "keyframe larger than byte budget is not cached"


def test_ingest_server_enables_keepalive_and_closes_idle_socket() -> None:
    import pytest

    with pytest.raises(ValueError):
        media.IngestServer(media.Hub(), port=0, idle_timeout=0.0)

    hub = media.Hub()
    server = media.IngestServer(
        hub, port=0, fallback_name="video1", bind_host="127.0.0.1", idle_timeout=0.2
    )
    server.start()
    try:
        host = str(server.server_address[0])
        port = int(server.server_address[1])
        with socket.create_connection((host, port), timeout=5) as client:
            client.settimeout(2.0)
            start = time.monotonic()
            assert client.recv(16) == b"", "idle ingest socket must be closed after idle_timeout"
            assert time.monotonic() - start < 2.0
    finally:
        server.stop()


def test_enable_keepalive_sets_so_keepalive() -> None:
    left, right = socket.socketpair()
    try:
        media._enable_keepalive(left)
        assert left.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
    finally:
        left.close()
        right.close()
