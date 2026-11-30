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


def _doctor(argv: list[str], env: MutableMapping[str, str]) -> int:
    here = Path(__file__).resolve().parent
    # A checkout or the image keeps scripts/ beside src/; the wheel carries the script inside the package.
    for script in (here.parents[1] / "scripts" / "osprey-doctor.sh", here / "_scripts" / "osprey-doctor.sh"):
        if script.is_file():
            if "--config" not in argv and env.get("OSPREY_CONFIG_FILE"):
                argv = ["--config", env["OSPREY_CONFIG_FILE"], *argv]
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(here.parent), env.get("PYTHONPATH")]))
            os.execv("/bin/sh", ["sh", str(script), *argv])
    print("osprey: scripts/osprey-doctor.sh was not found next to this install", file=sys.stderr)
    return 1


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
    "manage": ("point a camera at this Osprey (adopt)", _module("manage")),
    "adopt": ("same as manage", _module("manage")),
    "custody": ("move a camera between controllers", _module("custody")),
    "cert": ("cert show|ensure: the control certificate", lambda a, e: cert_command(a, e)),
    "probe": ("data bundle for an unsupported camera model", _module("probe")),
    "protect-guard": ("check or create the UniFi firewall policy", _module("protect_guard")),
    "assist": ("the optional Assist helper", _module("assist.cli")),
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
