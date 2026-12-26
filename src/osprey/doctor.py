"""Read-only deployment diagnostics (``osprey doctor``).

The checks, their ``OK``/``WARNING``/``ERROR`` prefixes and the exit code (1 when any ERROR) match
``scripts/osprey-doctor.sh``, which stays for the Homebrew and Chocolatey launchers that install
without the controller. Nothing here changes camera, firewall, Compose or Frigate state.
"""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path

USAGE = """Usage: osprey doctor [options]

Options:
  --host ADDRESS       Osprey advertised host (or OSPREY_HOST)
  --camera ADDRESS     camera address to route-test
  --callback URL        callback URL that must be reachable (or OSPREY_CALLBACK_URL)
  --frigate URL        existing Frigate URL to health-check
  --config PATH        JSON config to validate (default: osprey.json)
  --ports LIST         comma-separated ports (default: 7442,7444,7550,8000,8554)
  --help
"""
DEFAULT_PORTS = "7442,7444,7550,8000,8554"
_HOSTNAME = re.compile(r"[A-Za-z0-9_.-]{1,253}")


class Report:
    def __init__(self) -> None:
        self.errors = 0
        self.warnings = 0

    def ok(self, text: str) -> None:
        print(f"OK      {text}")

    def warn(self, text: str) -> None:
        print(f"WARNING {text}")
        self.warnings += 1

    def fail(self, text: str) -> None:
        print(f"ERROR   {text}")
        self.errors += 1


def _quiet(command: Sequence[str]) -> bool:
    try:
        return subprocess.run(command, capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _has_route(address: str) -> bool:
    if shutil.which("ip"):
        return _quiet(["ip", "route", "get", address])
    try:  # the release image has no ip: connecting a UDP socket asks the kernel for a route
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.connect((address, 9))
        return True
    except OSError:
        return False


def _http_ok(url: str) -> bool:
    if shutil.which("curl"):
        return _quiet(["curl", "-fsS", "--connect-timeout", "3", "--max-time", "5", url])
    try:
        with urllib.request.urlopen(url, timeout=5) as reply:  # noqa: S310 - http(s) checked by the caller
            reply.read(1)
        return True
    except (OSError, ValueError):
        return False


def _host_valid(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip("[]"))
        return True
    except ValueError:
        return _HOSTNAME.fullmatch(value) is not None


def _listening(port: str) -> bool:
    out = subprocess.run(["ss", "-H", "-ltn"], capture_output=True, text=True, timeout=10, check=False).stdout
    return any(len(f) > 3 and f[3].endswith(f":{port}") for f in map(str.split, out.splitlines()))


def run(argv: Sequence[str], env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    host, camera = env.get("OSPREY_HOST", ""), env.get("OSPREY_CAMERA_IP", "")
    callback, frigate = env.get("OSPREY_CALLBACK_URL", ""), env.get("OSPREY_FRIGATE_URL", "")
    config_file = "osprey.json"
    if not Path("osprey.json").is_file() and Path("cuckoo.json").is_file():
        config_file = "cuckoo.json"  # pre-0.9 name
    ports = DEFAULT_PORTS
    args = list(argv)
    while args:
        flag = args.pop(0)
        if flag in ("--help", "-h"):
            print(USAGE, end="")
            return 0
        if flag not in ("--host", "--camera", "--callback", "--frigate", "--config", "--ports") or not args:
            print(USAGE, end="", file=sys.stderr)
            return 2
        value = args.pop(0)
        if flag == "--host":
            host = value
        elif flag == "--camera":
            camera = value
        elif flag == "--callback":
            callback = value
        elif flag == "--frigate":
            frigate = value
        elif flag == "--config":
            config_file = value
        else:
            ports = value

    r = Report()
    if not host:
        r.fail("set --host or OSPREY_HOST so callbacks and advertised URIs are routable")
    elif host in ("0.0.0.0", "::"):
        r.fail("--host must be a concrete LAN address, not a wildcard")
    elif _host_valid(host):
        r.ok(f"advertised host is valid: {host}")
    else:
        r.fail(f"invalid advertised host: {host}")

    loaded_config: dict[str, object] | None = None
    if Path(config_file).is_file():
        from . import config
        try:
            loaded_config = config.load(config_file)
            config.validate_runtime(config.merged(loaded_config))
        except (OSError, ValueError, TypeError) as exc:
            print(exc, file=sys.stderr)
            r.fail(f"configuration is invalid: {config_file}")
        else:
            r.ok(f"configuration is valid: {config_file}")
    else:
        r.warn(f"configuration file not found: {config_file} (CLI/environment settings may be intentional)")

    # Protect dual adoption: the physical camera must not be adoptable by Protect.
    ports_cfg = loaded_config.get("ports") if isinstance(loaded_config, dict) else None
    read_only_port = ports_cfg.get("onvif_read_only") if isinstance(ports_cfg, dict) else None
    if isinstance(read_only_port, int) and not isinstance(read_only_port, bool):
        console = env.get("OSPREY_UNIFI_CONSOLE")
        if console and env.get("OSPREY_UNIFI_API_KEY_FILE") and camera:
            if _quiet([sys.executable, "-m", "osprey.protect_guard", "--console", console, "--camera-ip", camera]):
                r.ok("UniFi firewall guard keeps Protect off the physical camera")
            else:
                r.warn("no UniFi firewall guard for the physical camera: run osprey protect-guard (docs/protect-guard.md)")
        else:
            r.warn("read-only ONVIF persona is on: make sure Protect cannot adopt the physical camera "
                   "(osprey protect-guard, docs/protect-guard.md)")

    if shutil.which("docker") and _quiet(["docker", "compose", "version"]):
        r.ok("Docker Compose is available")
    elif shutil.which("podman") and _quiet(["podman", "compose", "version"]):
        r.ok("Podman Compose is available")
    else:
        r.warn("neither Docker Compose nor Podman Compose is available (needed only for a compose deployment)")

    if shutil.which("ss"):
        for port in ports.split(","):
            if not port.isdigit():
                r.fail(f"invalid port in --ports: {port}")
            elif _listening(port):
                r.warn(f"TCP port {port} is already listening")
            else:
                r.ok(f"TCP port {port} is available")
    else:
        r.warn("ss is unavailable; skipped local port checks")

    if camera:
        if _has_route(camera):
            r.ok(f"camera has a kernel route: {camera}")
        else:
            r.fail(f"camera has no kernel route: {camera}")

    if callback:
        if not callback.startswith(("http://", "https://")):
            r.fail("callback URL must start with http:// or https://")
        elif _http_ok(callback):
            r.ok(f"callback URL responded: {callback}")
        else:
            r.fail(f"callback URL did not respond: {callback}")

    if frigate:
        frigate = frigate.rstrip("/")
        if not frigate.startswith(("http://", "https://")):
            r.fail("Frigate URL must start with http:// or https://")
        elif _http_ok(f"{frigate}/api/version"):
            r.ok(f"Frigate API responded: {frigate}")
        else:
            r.warn(f"Frigate API did not respond (it may require auth or be firewalled): {frigate}")

    print(f"Summary: {r.errors} error(s), {r.warnings} warning(s)")
    return 0 if r.errors == 0 else 1
