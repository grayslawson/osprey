# Tasks: Installable Python Package and Single `osprey` CLI

**Input**: [plan.md](plan.md), [spec.md](spec.md). Not started. Sequence after the ptz-watchdog,
onvif-auth-profile-s, rtsp-hardening and web-ui branches merge, because they edit `osprey/`.

## Phase 1: Package move (no behaviour change)

- [x] T001 Move `osprey/*.py` (excluding `tests/` and `harness/`) to `src/osprey/` with `git mv`
- [x] T002 Convert flat imports to relative imports (no `osprey/` shim: nothing outside this repository imports the flat modules)
- [x] T003 Update `mypy.ini`, `pytest` config and `.github/workflows/test.yml` paths
- [x] T004 Confirm `make check` passes on the source tree with no change in test count

## Phase 2: CLI and runtime contract

- [x] T005 Add `src/osprey/cli.py` (landed as flat `osprey/cli.py`; moves with T001) with `run` as the default subcommand
- [x] T006 Port `scripts/osprey-doctor.sh` checks to `osprey doctor` (`src/osprey/doctor.py`) with the same prefixes and exit codes; the shell script stays for the Homebrew and Chocolatey launchers, and one contract test file runs against both
- [x] T007 Add `healthcheck`, `version`, `config validate`, `setup`, `manage`, `custody`, `cert`
- [x] T008 Implement configuration precedence and `OSPREY_STATE_DIR` / `$STATE_DIRECTORY` resolution
- [x] T009 Implement `*_FILE` secret lookup and `$CREDENTIALS_DIRECTORY`
- [x] T010 Add unauthenticated `/healthz` and `/readyz`; tests for both
      (landed ahead of the package move, in `osprey/onvif.py`: `/readyz` is `200`
      once the RTSP listener is bound and the camera is adopted and connected)

## Phase 3: Versioning and distribution

- [x] T011 Dropped hatch-vcs: `VERSION` stays the single source (hatch reads it; the image, Nix package and the tag check use the same file, and none of them has `.git`). `/healthz` now reports `version`
- [x] T012 Replace the transitional `osprey_ptz/_app` launcher with the real package; delete `packaging/pypi/`
- [x] T013 Wheel-install test: the `wheel-suite` CI job runs `tests/` against the installed wheel in a clean venv
- [x] T014 Dropped: the image, Nix package and Proxmox unit run the same `src/` tree the wheel is built from (downstream packagers vendor that layout through `PYTHONPATH`), and `wheel-suite` plus the wheel smoke test cover the wheel itself. Rebuilding them from the wheel adds no behaviour and would break that contract

## Phase 4: Verification

- [x] T015 `systemd-analyze security` on the packaged units scores 2.0 or lower (1.2, measured offline on the rendered units)
- [x] T016 Update `docs/configuration.md`, `docs/nixos.md`, `docs/installation.md`, and `CHANGELOG.md`
