# Osprey quality map

This ledger records what each domain's tests prove. It does not claim that
every integration is production-ready. Update a row when code, tests or
supported installations change.

| Domain | Primary code | Evidence | Current bar |
| --- | --- | --- | --- |
| Camera control and adoption | `src/osprey/controller.py`, `src/osprey/adoption.py`, `src/osprey/ptz.py` | `tests/test_adoption_flow.py`, `tests/test_layers.py` | Unit and fake-peer coverage; hardware validation is opt-in |
| ONVIF and discovery | `src/osprey/onvif.py`, `src/osprey/discovery.py` | `tests/test_onvif*.py`, `tests/test_discovery.py` | Contract tests for profiles, PTZ, auth, and discovery |
| Media and RTSP | `src/osprey/media.py`, `src/osprey/rtsp.py`, `src/osprey/snapshots.py` | `tests/test_rtsp.py`, `tests/test_rtsp_session.py`, `tests/test_media.py`, `tests/test_snapshots.py` | Codec and authentication behavior covered without hardware |
| Administration and setup | `src/osprey/setup_wizard.py`, `src/osprey/main.py` | `tests/test_setup_wizard.py`, `tests/test_stack.py` | Safe generated state, error paths, and restart behavior |
| Distribution | `docker/`, `homeassistant/`, `nix/`, `packaging/` | `homeassistant/validate.sh`, package workflow, Compose checks | Metadata and build inputs validated in CI |
| Patrol and media persona | `src/osprey/sentry*.py`, `src/osprey/identity.py`, `src/osprey/discovery.py` | `tests/test_sentry*.py`, `tests/test_media_persona.py` | Fake-peer coverage; no hardware run in CI |
| Security and operations | `SECURITY.md`, `scripts/osprey-doctor.sh` | `scripts/validate-repo.sh`, Trivy workflow, doctor tests | Explicit trust boundaries; deployment-specific verification remains required |

## Updating the ledger

When a row’s bar changes, include the reason, verification command, and any
remaining limitation in the same pull request. Do not mark a domain complete
solely because a test exists; record the boundary and what the test does not
cover. Keep credentials, private addresses, and production observations out of
this file.
