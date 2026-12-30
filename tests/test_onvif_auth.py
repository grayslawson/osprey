"""Regression tests for optional ONVIF WS-Security authentication."""

from __future__ import annotations

import base64
import hashlib
import os
import time
from pathlib import Path
from typing import Any

from osprey import onvif
import pytest


def _request(
    *,
    username: str = "frigate",
    password: str = "correct horse",
    nonce: bytes = b"0123456789abcdef",
    created: str | None = None,
) -> bytes:
    timestamp = created or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    digest = base64.b64encode(
        hashlib.sha1(nonce + timestamp.encode() + password.encode()).digest()
    ).decode()
    return onvif.envelope(
        f"""
        <s:Header>
          <wsse:Security xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">
            <wsse:UsernameToken>
              <wsse:Username>{username}</wsse:Username>
              <wsse:Password Type="...#PasswordDigest">{digest}</wsse:Password>
              <wsse:Nonce EncodingType="...#Base64Binary">{base64.b64encode(nonce).decode()}</wsse:Nonce>
              <wsu:Created xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">{timestamp}</wsu:Created>
            </wsse:UsernameToken>
          </wsse:Security>
        </s:Header>
        <s:Body><tds:GetDeviceInformation xmlns:tds="http://www.onvif.org/ver10/device/wsdl" /></s:Body>
        """
    ).encode()


def test_username_token_accepts_second_precision_and_rejects_replay() -> None:
    auth = onvif.OnvifAuth("frigate", "correct horse")
    payload = _request()
    assert auth.valid(payload)
    assert not auth.valid(payload)


def test_username_token_accepts_fractional_timestamp() -> None:
    auth = onvif.OnvifAuth("frigate", "correct horse")
    assert auth.valid(_request(created=time.strftime("%Y-%m-%dT%H:%M:%S.123Z", time.gmtime())))


def test_username_token_accepts_zeep_offset_timestamp() -> None:
    # zeep (onvif-zeep, used by Frigate) sends Created as 2026-11-24T20:12:44+00:00, not ...Z.
    auth = onvif.OnvifAuth("frigate", "correct horse")
    assert auth.valid(_request(created=time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())))


def test_username_token_rejects_timestamp_without_zone() -> None:
    auth = onvif.OnvifAuth("frigate", "correct horse")
    assert not auth.valid(_request(created=time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), nonce=b"0123456789zonele"))


def test_username_token_rejects_bad_credentials_and_stale_timestamp() -> None:
    auth = onvif.OnvifAuth("frigate", "correct horse")
    assert not auth.valid(_request(username="intruder"))
    stale = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 301))
    assert not auth.valid(_request(created=stale, nonce=b"fedcba9876543210"))


def test_username_token_rejects_malformed_nonce() -> None:
    auth = onvif.OnvifAuth("frigate", "correct horse")
    assert not auth.valid(_request(nonce=b"short"))


def test_password_file_is_supported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    password_file = tmp_path / "onvif-password"
    password_file.write_text("correct horse\n", encoding="utf-8")
    monkeypatch.delenv("OSPREY_ONVIF_PASSWORD", raising=False)
    monkeypatch.setenv("OSPREY_ONVIF_USERNAME", "frigate")
    monkeypatch.setenv("OSPREY_ONVIF_PASSWORD_FILE", os.fspath(password_file))
    auth = onvif.OnvifAuth.from_environment()
    assert auth.enabled
    assert auth.valid(_request())


def test_partial_configuration_does_not_enable_anonymous_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OSPREY_ONVIF_USERNAME", "frigate")
    monkeypatch.delenv("OSPREY_ONVIF_PASSWORD", raising=False)
    monkeypatch.delenv("OSPREY_ONVIF_PASSWORD_FILE", raising=False)
    with pytest.raises(RuntimeError):
        onvif.OnvifAuth.from_environment()
    assert not onvif.OnvifAuth("frigate", None).valid(_request())


def _digest_header(
    verifier: Any, username: str, password: str, method: str, uri: str,
    nonce: str, nc: str = "00000001", cnonce: str = "abc123", qop: str = "auth",
) -> str:
    ha1 = hashlib.md5(f"{username}:{verifier.realm}:{password}".encode()).hexdigest()
    ha2 = hashlib.md5(f"{method}:{uri}".encode()).hexdigest()
    if qop:
        response = hashlib.md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}".encode()).hexdigest()
        return (
            f'Digest username="{username}", realm="{verifier.realm}", nonce="{nonce}", '
            f'uri="{uri}", qop={qop}, nc={nc}, cnonce="{cnonce}", response="{response}"'
        )
    response = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
    return (
        f'Digest username="{username}", realm="{verifier.realm}", nonce="{nonce}", '
        f'uri="{uri}", response="{response}"'
    )


def test_digest_verifier_enforces_monotonic_nc_and_unescapes_quoted_fields() -> None:
    import re
    from osprey.principals import DigestVerifier, Principal, _digest_fields

    fields = _digest_fields(r'username="a\"b\\c", realm="test"')
    assert fields == {"username": 'a"b\\c', "realm": "test"}

    user = Principal('a"b\\c', "pw-123")
    verifier = DigestVerifier("Osprey", lambda name: user if name == user.username else None)
    nonce = re.search(r'nonce="([^"]+)"', verifier.challenge()).group(1)  # type: ignore[union-attr]

    def hdr(nc: str, password: str = "pw-123") -> str:
        ha1 = hashlib.md5(f"{user.username}:{verifier.realm}:{password}".encode()).hexdigest()
        ha2 = hashlib.md5(b"GET:/x").hexdigest()
        resp = hashlib.md5(f"{ha1}:{nonce}:{nc}:c1:auth:{ha2}".encode()).hexdigest()
        return (
            f'Digest username="a\\"b\\\\c", realm="Osprey", nonce="{nonce}", '
            f'uri="/x", qop=auth, nc={nc}, cnonce="c1", response="{resp}"'
        )

    assert verifier.authenticate(hdr("00000001"), "GET", "/x") == user
    assert verifier.authenticate(hdr("00000001"), "GET", "/x") is None  # replay rejected
    assert verifier.authenticate(hdr("00000005", password="wrong"), "GET", "/x") is None
    assert verifier.authenticate(hdr("00000002"), "GET", "/x") == user  # bad attempt did not advance nc
    assert verifier.authenticate(hdr("00000001"), "GET", "/x") is None  # decrease rejected
    assert verifier.authenticate(hdr("00000000"), "GET", "/x") is None  # zero nc rejected
    assert verifier.authenticate(hdr("nothex"), "GET", "/x") is None


def test_digest_verifier_pending_flood_cannot_evict_active_nonce() -> None:
    import re
    from osprey.principals import DigestVerifier, Principal

    user = Principal("cam", "secret")
    verifier = DigestVerifier("Osprey", lambda name: user if name == "cam" else None)
    active = re.search(r'nonce="([^"]+)"', verifier.challenge()).group(1)  # type: ignore[union-attr]
    assert verifier.authenticate(_digest_header(verifier, "cam", "secret", "GET", "/x", active, "00000001"), "GET", "/x") == user

    for _ in range(verifier.MAX_NONCES * 2):
        verifier.challenge()

    assert active in verifier._nonces
    assert len(verifier._nonces) <= verifier.MAX_NONCES
    assert verifier.authenticate(_digest_header(verifier, "cam", "secret", "GET", "/x", active, "00000002"), "GET", "/x") == user


def test_parse_principal_rejects_del_control_character() -> None:
    from osprey.principals import parse_principal

    with pytest.raises(ValueError, match="control characters"):
        parse_principal({"username": "u", "password": "bad\x7fpassword"}, 0)
