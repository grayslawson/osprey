"""Read-only deployment diagnostics (``osprey doctor``).

The checks, their ``OK``/``WARNING``/``ERROR`` prefixes and the exit code (1 when any ERROR) match
``scripts/osprey-doctor.sh``, which stays for the Homebrew and Chocolatey launchers that install
without the controller. Nothing here changes camera, firewall, Compose or Frigate state.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

USAGE = """Usage: osprey doctor [options]

Options:
  --host ADDRESS       Osprey advertised host (or OSPREY_HOST)
  --camera ADDRESS     camera address to route-test
  --callback URL        callback URL that must be reachable (or OSPREY_CALLBACK_URL)
  --frigate URL        existing Frigate URL to health-check
  --config PATH        JSON config to validate (default: osprey.json)
  --state-dir PATH     state directory to inspect (or OSPREY_STATE_DIR)
  --cert PATH          TLS certificate PEM to check for expiry (or OSPREY_CERT_FILE)
  --ports LIST         comma-separated ports (default: 7442,7444,7550,8000,8554)
  --json               emit structured JSON instead of plain text
  --help
"""
DEFAULT_PORTS = "7442,7444,7550,8000,8554"
CERT_WARN_DAYS = 30
_HOSTNAME = re.compile(r"[A-Za-z0-9_.-]{1,253}")


class Report:
    def __init__(self, *, as_json: bool = False) -> None:
        self.as_json = as_json
        self.errors = 0
        self.warnings = 0
        self.checks: list[dict[str, str]] = []

    def _record(self, status: str, prefix: str, text: str) -> None:
        self.checks.append({"status": status, "message": text})
        if not self.as_json:
            print(f"{prefix:<8}{text}")

    def ok(self, text: str) -> None:
        self._record("ok", "OK", text)

    def warn(self, text: str) -> None:
        self.warnings += 1
        self._record("warning", "WARNING", text)

    def fail(self, text: str) -> None:
        self.errors += 1
        self._record("error", "ERROR", text)

    def emit_summary(self) -> None:
        if self.as_json:
            print(json.dumps({
                "ok": self.errors == 0,
                "errors": self.errors,
                "warnings": self.warnings,
                "checks": self.checks,
            }, indent=2))
        else:
            print(f"Summary: {self.errors} error(s), {self.warnings} warning(s)")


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


def _is_loopback(value: str) -> bool:
    bare = value.strip("[]").lower()
    if bare == "localhost":
        return True
    try:
        return ipaddress.ip_address(bare).is_loopback
    except ValueError:
        return False


def _cert_not_after(path: Path) -> datetime | None:
    """Return the certificate's UTC NotAfter timestamp, or None if no parser is available.

    Raises ValueError or OSError if the file exists but cannot be parsed as an X.509 cert.
    """
    if shutil.which("openssl"):
        proc = subprocess.run(
            ["openssl", "x509", "-in", str(path), "-noout", "-enddate"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if proc.returncode != 0:
            raise ValueError(proc.stderr.strip() or "openssl could not read certificate")
        line = proc.stdout.strip()
        if not line.startswith("notAfter="):
            raise ValueError("unexpected openssl -enddate output")
        raw_date = line.split("=", 1)[1].strip()
        try:
            parsed = parsedate_to_datetime(raw_date)
        except (TypeError, ValueError):
            parsed = datetime.strptime(raw_date, "%b %d %H:%M:%S %Y %Z")
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    try:
        from cryptography import x509
    except ImportError:
        return None
    cert = x509.load_pem_x509_certificate(path.read_bytes())
    return cert.not_valid_after_utc


def _check_state_dir(r: Report, state_dir: str) -> None:
    path = Path(state_dir)
    if not path.exists():
        r.warn(f"state directory does not exist yet: {state_dir}")
        return
    if not path.is_dir():
        r.fail(f"state directory is not a directory: {state_dir}")
        return
    if not os.access(path, os.W_OK):
        r.fail(f"state directory is not writable: {state_dir}")
        return
    if os.name != "nt":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o022:
            r.warn(f"state directory permissions are too open ({oct(mode)}): {state_dir}")
            return
    r.ok(f"state directory is writable: {state_dir}")


def _check_cert(r: Report, cert_path: Path) -> None:
    try:
        not_after = _cert_not_after(cert_path)
    except (OSError, ValueError) as exc:
        r.fail(f"TLS certificate is unreadable or invalid ({cert_path}): {exc}")
        return
    if not_after is None:
        r.warn(f"cannot inspect TLS certificate expiry (openssl unavailable): {cert_path}")
        return
    now = datetime.now(timezone.utc)
    date_text = not_after.strftime("%Y-%m-%d")
    remaining = not_after - now
    if remaining <= timedelta(0):
        r.fail(f"TLS certificate has expired ({date_text}): {cert_path}")
    elif remaining <= timedelta(days=CERT_WARN_DAYS):
        days = max(0, remaining.days)
        r.warn(f"TLS certificate expires in {days} day(s) ({date_text}): {cert_path}")
    else:
        r.ok(f"TLS certificate is valid until {date_text}: {cert_path}")


def _listening(port: str) -> bool:
    out = subprocess.run(["ss", "-H", "-ltn"], capture_output=True, text=True, timeout=10, check=False).stdout
    return any(len(f) > 3 and f[3].endswith(f":{port}") for f in map(str.split, out.splitlines()))


def run(argv: Sequence[str], env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    host, camera = env.get("OSPREY_HOST", ""), env.get("OSPREY_CAMERA_IP", "")
    callback, frigate = env.get("OSPREY_CALLBACK_URL", ""), env.get("OSPREY_FRIGATE_URL", "")
    state_dir = env.get("OSPREY_STATE_DIR", "").strip() or env.get("STATE_DIRECTORY", "").split(":")[0].strip()
    cert_arg = env.get("OSPREY_CERT_FILE", "").strip()
    as_json = False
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
        if flag == "--json":
            as_json = True
            continue
        if flag not in ("--host", "--camera", "--callback", "--frigate", "--config",
                        "--state-dir", "--cert", "--ports") or not args:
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
        elif flag == "--state-dir":
            state_dir = value
        elif flag == "--cert":
            cert_arg = value
        else:
            ports = value

    r = Report(as_json=as_json)
    if not host:
        r.fail("set --host or OSPREY_HOST so callbacks and advertised URIs are routable")
    elif host in ("0.0.0.0", "::"):
        r.fail("--host must be a concrete LAN address, not a wildcard")
    elif not _host_valid(host):
        r.fail(f"invalid advertised host: {host}")
    elif _is_loopback(host):
        r.warn(f"advertised host is loopback ({host}); cameras on the LAN cannot reach it")
    else:
        r.ok(f"advertised host is valid: {host}")

    loaded_config: dict[str, object] | None = None
    if Path(config_file).is_file():
        from . import config
        try:
            loaded_config = config.load(config_file)
            merged_config = config.merged(loaded_config)
            config.validate_runtime(merged_config)
            config.validate_cameras(merged_config.get("cameras"))
            from . import mqtt_bridge
            mqtt_bridge.MqttConfig.from_mapping(merged_config.get("mqtt"))
        except (OSError, ValueError, TypeError) as exc:
            print(exc, file=sys.stderr)
            r.fail(f"configuration is invalid: {config_file}")
        else:
            r.ok(f"configuration is valid: {config_file}")
    else:
        r.warn(f"configuration file not found: {config_file} (CLI/environment settings may be intentional)")

    if state_dir:
        _check_state_dir(r, state_dir)

    cert_path: Path | None = None
    if cert_arg:
        cert_path = Path(cert_arg)
    elif state_dir:
        from . import config
        candidate = Path(config.with_legacy(os.path.join(state_dir, "osprey.pem"), config.LEGACY_CERT_PATH))
        if candidate.is_file():
            cert_path = candidate
    else:
        from . import config
        candidate = Path(config.with_legacy("osprey.pem", config.LEGACY_CERT_PATH))
        if candidate.is_file():
            cert_path = candidate
    if cert_path is not None:
        if cert_path.is_file():
            _check_cert(r, cert_path)
        elif cert_arg:
            r.fail(f"TLS certificate file not found: {cert_path}")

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
        for raw_port in ports.split(","):
            port = raw_port.strip()
            if not port.isdigit() or not 1 <= int(port) <= 65535:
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

    r.emit_summary()
    return 0 if r.errors == 0 else 1
