# Osprey Self-Hosted Telemetry Collector & Observatory

Zero-dependency Python 3.13 stack for opt-in telemetry across `osprey`,
`raptor-optics` (and legacy `raptor-vision`), and `kestrel`:

- **`ingest_server.py`** (`127.0.0.1:8096`): HTTP collector accepting
  `install_heartbeat`, `crash_report`, and `user_feedback` events, plus cached
  GitHub release lookup at `GET /v1/latest.json`.
- **`dashboard/server.py` + `dashboard/index.html`** (`127.0.0.1:8097`):
  Dark-mode Observatory UI with live SSE updates, version/OS/arch/method
  breakdowns, feature adoption, crash fingerprint inspection, GitHub release and
  traffic metrics, and an Auto-Triage Problems view.
- **`scripts/triage-telemetry.py`**: Scans `events-*.jsonl` over a rolling 168h
  window and opens/updates deduplicated `telemetry-auto` GitHub issues routed to
  the right repository.
- **`.github/workflows/daily-issue-autofix.yml`**: Daily scheduled workflow that
  attempts to fix open `telemetry-auto` / `autofix-ready` issues, validates the
  repo gates, opens a PR with `Fixes #<n>`, and enables auto-merge.

## Privacy Guarantees

- Telemetry is strictly opt-in in client applications.
- Collector binds to `127.0.0.1:8096` and dashboard to `127.0.0.1:8097` by
  default (sit behind Traefik or Caddy TLS for public ingest).
- Bodies larger than **16 KiB** return `413 Payload Too Large`; malformed JSON
  or unknown schemas return `400 Bad Request`.
- Per-IP rate limiting (`60 req/min` default) runs strictly in memory; the IP is
  discarded immediately after checking. IP addresses, `User-Agent`, and request
  headers are never logged or written to disk.
- Daily rotated logs live at `<data-dir>/events-YYYY-MM-DD.jsonl` (UTC).
- `GET /v1/latest.json` deduplicates daily update checks in RAM using a random
  32-byte salt rotated and wiped at UTC midnight. Only aggregate integer counts
  are written to `update-checks-YYYY-MM-DD.json`.
- Public GitHub issues created by triage or feedback forwarding scrub URLs,
  emails, tokens, credentials, IPv4/IPv6 addresses, MAC addresses, UUIDs, and
  absolute filesystem paths. `install_id` is never published.

## Standalone Quick Start (Python 3.13+)

Start the collector:

```sh
OSPREY_TELEMETRY_DIR=./telemetry-data \
OSPREY_TELEMETRY_PORT=8096 \
python3 deploy/telemetry/ingest_server.py
```

Verify health:

```sh
curl -sS http://127.0.0.1:8096/health
# {"ok":true,"service":"osprey-telemetry","schema_version":1}
```

Start the Observatory dashboard:

```sh
OSPREY_LOCAL_TELEMETRY_DIR=./telemetry-data \
OSPREY_DASHBOARD_PORT=8097 \
python3 deploy/telemetry/dashboard/server.py
```

Open `http://127.0.0.1:8097`. Set `OSPREY_GITHUB_TOKEN` (fine-grained PAT with
**Administration: Read** and **Contents: Read**) to include 14-day GitHub
Traffic views and clones in the **GitHub & Releases** tab.

## NixOS Deployment (Traefik or Caddy)

Import [`vps-nixos-module.nix`](./vps-nixos-module.nix) in your host config:

```nix
{
  imports = [ ./deploy/telemetry/vps-nixos-module.nix ];

  services.ospreyTelemetry = {
    enable = true;
    domain = "telemetry.example.com";
    proxy = "traefik"; # or "caddy"
    acmeEmail = "admin@example.com";
    githubTokenFile = config.sops.secrets.OSPREY_GH_TOKEN.path;

    dashboard.enable = true; # loopback-only unless dashboard.domain is set
    triage.enable = true;    # runs scripts/triage-telemetry.py on a timer
  };
}
```

Both services run with `DynamicUser = true`, strict systemd sandboxing, and
`LoadCredential` so the GitHub token never lands in the Nix store.

## HTTP API

| Endpoint | Purpose |
| --- | --- |
| `GET /health` | Liveness probe (`{"ok":true,"service":"osprey-telemetry","schema_version":1}`) |
| `POST /v1/events` | Ingest `install_heartbeat`, `crash_report`, or `user_feedback` (<= 16 KiB) |
| `GET /v1/latest.json?app=osprey` | Cached GitHub release metadata (`?nocount=1` or `HEAD` skips counting) |

Supported `app` values and triage routing:

- `osprey` -> `grayslawson/osprey`
- `raptor-optics` -> `grayslawson/raptor-optics`
- `raptor-vision` -> `grayslawson/raptor-vision` (legacy)
- `kestrel` -> `grayslawson/kestrel`

## Automated Issue Triage

Analyze locally or read from stdin:

```sh
python3 scripts/triage-telemetry.py --dir ./telemetry-data
python3 scripts/triage-telemetry.py --dir ./telemetry-data --json
```

Sync deduplicated `telemetry-auto` issues to GitHub:

```sh
OSPREY_GH_TOKEN=<token> \
python3 scripts/triage-telemetry.py --dir ./telemetry-data --sync-github
```

Each issue embeds `<!-- telemetry-fp: <sha256> -->`. Recurring crashes PATCH
the existing open issue with updated counts instead of opening duplicates. If a
closed issue recurs after `closed_at`, it is reopened.

Environment variables:

- `OSPREY_TRIAGE_WINDOW_HOURS` (default `168`)
- `OSPREY_TRIAGE_CRASH_MIN` (default `3`)
- `OSPREY_TRIAGE_MIN_INSTALLS` (default `1`)
- `OSPREY_TRIAGE_MAX_NEW_PER_RUN` (default `5`)

## Daily Issue Autofix Workflow

`.github/workflows/daily-issue-autofix.yml` runs daily (and on
`workflow_dispatch`). It looks for open `telemetry-auto` or `autofix-ready`
issues, creates `autofix/issue-<n>`, invokes a configured AI coding CLI when
one of `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `GEMINI_API_KEY` is present
(skipping cleanly with a summary if none is set), validates with:

1. `ruff check .`
2. `python -m pytest -q tests`
3. `sh scripts/validate-repo.sh`

When validation passes, it opens a pull request with `Fixes #<n>` and runs
`gh pr merge --auto --squash` so GitHub merges the PR automatically once
required CI checks pass.
