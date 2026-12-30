"""The ``osprey`` command: one dispatcher for every subcommand.

``osprey`` with no subcommand (or a leading ``-flag``) runs the controller, so
existing service units and containers keep working. The state directory and
credentials are resolved here once, so every subcommand sees the same layout:

* state directory: ``$OSPREY_STATE_DIR``, else systemd's ``$STATE_DIRECTORY``;
* a ``*_FILE`` secret variable that is unset falls back to the file of the same
  name under systemd's ``$CREDENTIALS_DIRECTORY`` (``LoadCredential=``).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, MutableMapping
from pathlib import Path

from . import config

# credential file name -> the variable the controller reads
CREDENTIALS = {
    "admin-password": "OSPREY_ADMIN_PASSWORD_FILE",
    "onvif-password": "OSPREY_ONVIF_PASSWORD_FILE",
    "rtsp-password": "OSPREY_RTSP_PASSWORD_FILE",
    "unifi-api-key": "OSPREY_UNIFI_API_KEY_FILE",
    "assist-token": "OSPREY_ASSIST_TOKEN_FILE",
}


def state_dir(env: MutableMapping[str, str] = os.environ) -> str | None:
    """OSPREY_STATE_DIR wins; systemd may pass several STATE_DIRECTORY entries, the first is ours."""
    named = env.get("OSPREY_STATE_DIR", "").strip() or env.get("STATE_DIRECTORY", "").split(":")[0].strip()
    return named or None


def prepare_environment(env: MutableMapping[str, str] = os.environ) -> None:
    """Fill in state-directory and credential defaults without overriding anything set."""
    state = state_dir(env)
    if state:
        env["OSPREY_STATE_DIR"] = state
        if not env.get("OSPREY_CONFIG_FILE"):
            env["OSPREY_CONFIG_FILE"] = config.with_legacy(
                os.path.join(state, config.DEFAULT_CONFIG_PATH), config.LEGACY_CONFIG_PATH)
    creds = env.get("CREDENTIALS_DIRECTORY", "").strip()
    if creds:
        for name, var in CREDENTIALS.items():
            if not env.get(var) and os.path.isfile(os.path.join(creds, name)):
                env[var] = os.path.join(creds, name)


def _with_state_cert(args: list[str], env: MutableMapping[str, str]) -> list[str]:
    """Default --cert to the state directory (keeping a pre-rename cuckoo.pem the camera trusts)."""
    state = state_dir(env)
    if not state or any(a == "--cert" or a.startswith("--cert=") for a in args):
        return args
    named = env.get("OSPREY_CERT_FILE", "").strip()
    cert = named or config.with_legacy(os.path.join(state, "osprey.pem"), config.LEGACY_CERT_PATH)
    return ["--cert", cert, *args]


def _config_path(explicit: str | None, env: MutableMapping[str, str]) -> str:
    return explicit or env.get("OSPREY_CONFIG_FILE") or config.with_legacy(
        config.DEFAULT_CONFIG_PATH, config.LEGACY_CONFIG_PATH)


def config_validate(argv: list[str], env: MutableMapping[str, str] = os.environ) -> int:
    """Check a config file the way the controller will, without starting anything."""
    parser = argparse.ArgumentParser(prog="osprey config validate", description=config_validate.__doc__)
    parser.add_argument("--config", help="config file (default: $OSPREY_CONFIG_FILE or the state directory)")
    path = _config_path(parser.parse_args(argv).config, env)
    try:
        if not os.path.exists(path):
            raise ValueError("file not found")
        effective = config.merged(config.load(path))
        config.validate_runtime(effective)
        cameras = config.validate_cameras(effective.get("cameras", []))
        config.validate_onvif(effective.get("onvif", {}), cameras)
        config.validate_ptz(effective.get("ptz"))
        config.validate_sentry(effective.get("sentry"))
        config.validate_assist(effective.get("assist"))
    except (OSError, ValueError) as exc:  # JSONDecodeError is a ValueError
        print(f"osprey: invalid config {path}: {exc}", file=sys.stderr)
        return 2
    print(f"osprey: config {path} is valid")
    return 0


def cert_command(argv: list[str], env: MutableMapping[str, str] = os.environ) -> int:
    """`cert show` prints the control certificate's fingerprint and expiry; `cert ensure` creates it."""
    parser = argparse.ArgumentParser(prog="osprey cert", description=cert_command.__doc__)
    parser.add_argument("action", choices=["show", "ensure"])
    parser.add_argument("--cert", help="PEM file (default: osprey.pem in the state directory)")
    parser.add_argument("--name", default="osprey", help="common name for a new certificate")
    args = parser.parse_args(argv)
    state = state_dir(env)
    path = Path(args.cert or env.get("OSPREY_CERT_FILE") or config.with_legacy(
        os.path.join(state or ".", "osprey.pem"), config.LEGACY_CERT_PATH))
    try:
        if args.action == "ensure":
            from unifiwire import certs
            certs.ensure(path, common_name=args.name)
        if not path.is_file():
            print(f"osprey: no certificate at {path}", file=sys.stderr)
            return 1
        # Reads the certificate only; the key in the same file is never printed.
        out = subprocess.run(["openssl", "x509", "-in", str(path), "-noout", "-subject", "-enddate", "-fingerprint", "-sha256"],
                             check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"osprey: cannot read the certificate: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(f"file: {path}\n{out.strip()}")
    return 0


def _backup_parts(state: Path) -> tuple[dict[str, object], object, object]:
    from . import backup, ptz
    from .presets import PresetStore
    from .sentry_manager import SentryStore
    from .sentry_runtime import SentryConfig

    preset_store = PresetStore(state / "osprey-presets.json")
    sentry_store = SentryStore(state / "sentry.json")
    raw_presets = preset_store._read()
    raw_sentries = sentry_store.load()
    camera_ids = sorted(set(raw_presets) | set(raw_sentries))
    parts: dict[str, backup.CameraPart] = {}
    for cid in camera_ids:
        presets = [p for p in preset_store.load(cid).values() if p.index != ptz.SCRATCH_INDEX]
        sentry_cfg = None
        if cid in raw_sentries:
            try:
                sentry_cfg = SentryConfig.from_mapping(raw_sentries[cid])
            except (ValueError, TypeError):
                sentry_cfg = None
        parts[cid] = backup.CameraPart(presets=presets, sentry=sentry_cfg)
    return parts, preset_store, sentry_store  # type: ignore[return-value]


def backup_command(argv: list[str], env: MutableMapping[str, str] = os.environ) -> int:
    """`backup export` writes presets and patrols as JSON; `backup restore` validates and applies one."""
    from . import backup

    parser = argparse.ArgumentParser(prog="osprey backup", description=backup_command.__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    p_export = sub.add_parser("export", help="export presets and patrol configuration")
    p_export.add_argument("--state-dir", help="state directory (default: $OSPREY_STATE_DIR)")
    p_export.add_argument("--out", type=Path, help="output file path (default: stdout)")

    p_restore = sub.add_parser("restore", help="validate and restore a backup bundle")
    p_restore.add_argument("file", type=Path, help="backup JSON file to restore")
    p_restore.add_argument("--state-dir", help="state directory (default: $OSPREY_STATE_DIR)")
    p_restore.add_argument("--dry-run", action="store_true", help="validate and show the plan without writing")

    args = parser.parse_args(argv)
    resolved_state = args.state_dir or state_dir(env) or "."
    state = Path(resolved_state)

    if args.action == "export":
        parts, _, _ = _backup_parts(state)
        document = backup.bundle(parts, None)  # type: ignore[arg-type]
        text = json.dumps(document, indent=2, sort_keys=True) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
            print(f"osprey: exported backup to {args.out}", file=sys.stderr)
        else:
            sys.stdout.write(text)
        return 0

    try:
        size = args.file.stat().st_size
    except OSError as exc:
        print(f"osprey: cannot read backup {args.file}: {exc}", file=sys.stderr)
        return 2
    if size > backup.MAX_BYTES:
        print(f"osprey: backup file exceeds {backup.MAX_BYTES} bytes", file=sys.stderr)
        return 2
    try:
        raw = json.loads(args.file.read_text(encoding="utf-8"))
        wanted, assist = backup.parse(raw)
    except (OSError, ValueError, backup.BackupError) as exc:
        print(f"osprey: invalid backup {args.file}: {exc}", file=sys.stderr)
        return 2

    plan: dict[str, object] = {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "assist": assist is not None,
        "cameras": {
            cid: {"presets": len(part.presets), "sentry": part.sentry is not None}
            for cid, part in wanted.items()
        },
    }
    if args.dry_run:
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0

    from .presets import PresetStore
    from .sentry_manager import SentryStore

    before_parts, preset_store_obj, sentry_store_obj = _backup_parts(state)
    preset_store: PresetStore = preset_store_obj  # type: ignore[assignment]
    sentry_store: SentryStore = sentry_store_obj  # type: ignore[assignment]
    old_sentries = sentry_store.load()
    old_presets_by_cam = {cid: preset_store.load(cid) for cid in wanted}
    try:
        snapshot = backup.write_snapshot(state / "backups", backup.bundle(before_parts, None))  # type: ignore[arg-type]
    except OSError as exc:
        print(f"osprey: cannot write pre-restore snapshot: {exc}", file=sys.stderr)
        return 1
    plan["snapshot"] = snapshot.name

    written_presets: list[str] = []
    try:
        for cid, part in wanted.items():
            merged = dict(old_presets_by_cam[cid])
            merged.update({p.index: p for p in part.presets})
            if not preset_store.save(cid, merged):
                raise OSError(f"cannot save presets for {cid}")
            written_presets.append(cid)
        new_sentries = dict(old_sentries)
        sentry_changed = False
        for cid, part in wanted.items():
            if part.sentry is not None:
                new_sentries[cid] = part.sentry.as_dict()
                sentry_changed = True
        if sentry_changed and not sentry_store.save(new_sentries):
            raise OSError("cannot save patrol settings")
    except OSError as exc:
        for cid in reversed(written_presets):
            preset_store.save(cid, old_presets_by_cam[cid])
        sentry_store.save(old_sentries)
        print(f"osprey: restore failed ({exc}); rolled back (snapshot: {snapshot.name})", file=sys.stderr)
        return 1

    print(json.dumps(plan, indent=2, sort_keys=True))
    return 0


def telemetry_command(argv: list[str], env: MutableMapping[str, str] = os.environ) -> int:
    """`telemetry status|preview|enable|disable|reset-id|report`: opt-in telemetry and redacted bug reports."""
    from . import telemetry

    parser = argparse.ArgumentParser(prog="osprey telemetry", description=telemetry_command.__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    p_status = sub.add_parser("status", help="show telemetry status and counters")
    p_status.add_argument("--json", action="store_true", help="emit JSON output")
    p_status.add_argument("--state-dir", help="state directory (default: $OSPREY_STATE_DIR)")

    p_preview = sub.add_parser("preview", help="print the exact redacted heartbeat payload")
    p_preview.add_argument("--state-dir", help="state directory (default: $OSPREY_STATE_DIR)")

    p_enable = sub.add_parser("enable", help="enable opt-in telemetry to an https:// endpoint")
    p_enable.add_argument("--endpoint", required=True, help="https:// collector endpoint URL")
    p_enable.add_argument("--state-dir", help="state directory (default: $OSPREY_STATE_DIR)")

    p_disable = sub.add_parser("disable", help="disable telemetry")
    p_disable.add_argument("--state-dir", help="state directory (default: $OSPREY_STATE_DIR)")

    p_reset = sub.add_parser("reset-id", help="replace the anonymous install_id with a new UUIDv4")
    p_reset.add_argument("--state-dir", help="state directory (default: $OSPREY_STATE_DIR)")

    p_report = sub.add_parser("report", help="write a pre-redacted JSON bug report for GitHub Issues")
    p_report.add_argument("--out", type=Path, help="output file path (default: stdout)")
    p_report.add_argument("--state-dir", help="state directory (default: $OSPREY_STATE_DIR)")

    args = parser.parse_args(argv)
    cfg_path = _config_path(None, env)
    resolved_state = args.state_dir or state_dir(env) or (str(Path(cfg_path).parent) if cfg_path else ".")
    state = Path(resolved_state)
    cfg_data: dict[str, object] = {}
    try:
        loaded = config.load(cfg_path)
        if isinstance(loaded, dict):
            cfg_data = loaded
    except (OSError, ValueError):
        cfg_data = {}
    raw_tel = cfg_data.get("telemetry")
    cfg_telemetry = raw_tel if isinstance(raw_tel, dict) else None
    client = telemetry.TelemetryClient(state, env=env, config_telemetry=cfg_telemetry)
    features = telemetry.detect_features(config_data=cfg_data, state_dir=state)

    if args.action == "status":
        info = client.status().as_dict()
        if args.json:
            print(json.dumps(info, indent=2, sort_keys=True))
        else:
            state_label = "enabled" if info["enabled"] else "disabled"
            print(f"telemetry: {state_label} (source: {info['source']})")
            print(f"endpoint: {info['endpoint'] or '(none)'}")
            print(f"install_id: {info['install_id']}")
            print(f"last_heartbeat: {info['last_heartbeat_at'] or 'never'}")
            print(f"crash_reports_sent: {info['crash_reports_sent']}")
        return 0

    if args.action == "preview":
        print(json.dumps(client.build_heartbeat(features), indent=2, sort_keys=True))
        return 0

    if args.action == "enable":
        try:
            st = client.enable(args.endpoint)
        except ValueError as exc:
            print(f"osprey: invalid telemetry endpoint: {exc}", file=sys.stderr)
            return 2
        print(f"osprey: telemetry enabled ({st.endpoint})")
        return 0

    if args.action == "disable":
        client.disable()
        print("osprey: telemetry disabled")
        return 0

    if args.action == "reset-id":
        new_id = client.reset_id()
        print(f"osprey: install_id reset to {new_id}")
        return 0

    report = client.build_bug_report(features=features)
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        print(f"osprey: wrote redacted bug report to {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


def _doctor(argv: list[str], env: MutableMapping[str, str]) -> int:
    from . import doctor
    if "--config" not in argv and env.get("OSPREY_CONFIG_FILE"):
        argv = ["--config", env["OSPREY_CONFIG_FILE"], *argv]
    return doctor.run(argv, env)


def _module(name: str, attr: str = "main") -> Callable[[list[str], MutableMapping[str, str]], int]:
    def run(argv: list[str], env: MutableMapping[str, str]) -> int:
        import importlib
        return int(getattr(importlib.import_module(f".{name}", __package__), attr)(argv) or 0)
    return run


def _run(argv: list[str], env: MutableMapping[str, str]) -> int:
    from . import main as controller
    return int(controller.main(_with_state_cert(argv, env)) or 0)


def _config(argv: list[str], env: MutableMapping[str, str]) -> int:
    if argv[:1] == ["validate"]:
        return config_validate(argv[1:], env)
    print("usage: osprey config validate [--config FILE]", file=sys.stderr)
    return 2


def _version(argv: list[str], env: MutableMapping[str, str]) -> int:
    from .version import get_version
    print(get_version())
    return 0


COMMANDS: dict[str, tuple[str, Callable[[list[str], MutableMapping[str, str]], int]]] = {
    "run": ("run the controller (the default)", _run),
    "setup": ("run the controller with the browser setup wizard open", lambda a, e: _run(["--setup", *a], e)),
    "doctor": ("read-only deployment diagnostics", _doctor),
    "healthcheck": ("exit 0 when /healthz answers", lambda a, e: _module("healthcheck")([], e)),
    "version": ("print the Osprey version", _version),
    "config": ("config validate: check a config file", _config),
    "backup": ("backup export|restore: presets and patrol state", backup_command),
    "manage": ("point a camera at this Osprey (adopt)", _module("manage")),
    "adopt": ("same as manage", _module("manage")),
    "custody": ("move a camera between controllers", _module("custody")),
    "cert": ("cert show|ensure: the control certificate", lambda a, e: cert_command(a, e)),
    "probe": ("data bundle for an unsupported camera model", _module("probe")),
    "protect-guard": ("check or create the UniFi firewall policy", _module("protect_guard")),
    "assist": ("the optional Assist helper", _module("assist.cli")),
    "telemetry": ("opt-in telemetry and redacted bug reports", telemetry_command),
}


def usage() -> str:
    width = max(map(len, COMMANDS))
    return "usage: osprey [command] [options]\n\n" + "\n".join(
        f"  {name:<{width}}  {text}" for name, (text, _) in COMMANDS.items()) + \
        "\n\nWith no command, or a leading --flag, osprey run is assumed."


def main(argv: list[str] | None = None, env: MutableMapping[str, str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    prepare_environment(env)
    if argv[:1] in (["help"], ["-h"], ["--help"]):
        print(usage())
        return 0
    command = argv[0] if argv and not argv[0].startswith("-") else "run"
    if command not in COMMANDS:
        print(f"osprey: unknown command {command!r}\n\n{usage()}", file=sys.stderr)
        return 2
    rest = argv[1:] if argv and argv[0] == command else argv
    return COMMANDS[command][1](rest, env)


if __name__ == "__main__":
    raise SystemExit(main())
