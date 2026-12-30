# Telemetry and bug reporting

Osprey does not send telemetry or crash reports unless you explicitly opt in.
When disabled (the default), no background network requests are made and no
crash hooks are installed.

## Opting in and out

Enable telemetry with an `https://` collector endpoint (loopback `http://` is
allowed only for local testing):

```sh
osprey telemetry enable --endpoint https://telemetry.example.org/ingest
```

Or set environment variables:

```sh
OSPREY_TELEMETRY=1
OSPREY_TELEMETRY_ENDPOINT=https://telemetry.example.org/ingest
```

You can also add a `telemetry` object to `osprey.json`:

```json
{
  "telemetry": {
    "enabled": true,
    "endpoint": "https://telemetry.example.org/ingest"
  }
}
```

Precedence is environment variables, then `telemetry.json` in the state
directory, then `osprey.json`, then off.

Check status, disable reporting, or rotate your anonymous identifier at any
time:

```sh
osprey telemetry status
osprey telemetry status --json
osprey telemetry disable
osprey telemetry reset-id
```

`telemetry.json` is written with mode `0600` on POSIX systems and stores a
random UUIDv4 `install_id` (never derived from a MAC address, IP address, or
hostname), your opt-in preference, and rate-limit timestamps.

## Inspecting what is sent

Print the exact heartbeat payload that would be sent:

```sh
osprey telemetry preview
```

Heartbeats (`install_heartbeat`) are sent at most once every 24 hours and
contain only:

- `schema_version`, `event`, `app`, `version`, and anonymous `install_id`
- `os`, `arch`, `python`, and coarse `install_method` (`docker`, `ha_addon`,
  `nixos`, `wheel`, or `source`)
- Boolean feature flags (`assist`, `mqtt`, `sentry`, `privacy_zones`,
  `multi_camera`, `onvif_read_only`) and a bucketed `camera_count_bucket`
  (`0`, `1`, `2-4`, or `5+`)

No camera names, IP addresses, MAC addresses, presets, credentials, or
snapshots are included.

## Automatic crash reports

When telemetry is enabled, Osprey wraps `sys.excepthook` and
`threading.excepthook` (chaining cleanly to any previous hook) to send
sanitized `crash_report` payloads:

- Messages are stripped of credentials in URLs, Bearer/Basic/Digest tokens,
  quoted secrets, IPv4/IPv6 addresses, MAC addresses, and absolute user paths.
- Tracebacks include only relative package paths, line numbers, and function
  names—never source lines or local variable values.
- Reports are deduplicated by a SHA-256 fingerprint of the exception type and
  relative frames: at most 1 report per fingerprint per hour, and at most 20
  reports per day.
- `KeyboardInterrupt`, `SystemExit`, and `GeneratorExit` are ignored.

Transport guarantees:

- Only `https://` endpoints (or loopback `http://`) are accepted; embedded
  credentials and URL fragments are rejected.
- HTTP redirects are refused.
- Sends use a 3-second timeout on a non-blocking daemon thread (for async
  events) and fail silently on network errors.

## Offline bug reports

Even with telemetry disabled, you can generate a pre-redacted JSON bundle to
attach to a GitHub Issue:

```sh
osprey telemetry report
osprey telemetry report --out bug-report.json
```

The manual bundle omits your `install_id` and collector endpoint so it is safe
to review and paste publicly.
