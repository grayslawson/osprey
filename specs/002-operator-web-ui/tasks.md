# Tasks: operator web UI

Phases 0 to 3 are in `spec.md` and shipped earlier. This list covers the rest.

## Phase 4: live video
- [x] Share one preview FFmpeg per camera between viewers (`osprey/preview.py`, up to 8)
- [x] WebCodecs over WebSocket for H.264 tracks (`osprey/livews.py`, `web/components/player.js`)
- [x] Fall back from WebCodecs to the picture preview, then to snapshots
- [x] Drop the go2rtc option (WebCodecs needs no extra service)
- [x] Tests: `test_livews.py`, `test_onvif.py`, `test_ui_browser_live.py` (two tabs decode H.264 in Chrome)

## Phase 6: backup and restore
- [x] Export presets with focus, the patrol and Assist state (`osprey/backup.py`, `osprey/assist/backup.py`)
- [x] Restore that checks everything first, keeps a snapshot and undoes every step on failure
- [x] Settings card to download and restore
- [x] Tests: `test_webapi_backup.py`, `test_assist_backup.py`, `test_ui_browser.py`
- [x] Lease pill (`components/lease.js`) and multi-camera grid (`components/cameras.js`); `test_ui_browser_cameras.py`

## Phase 7: privacy zones
- [x] Check what the G5 firmware supports: no message Osprey knows, so nothing is written to the camera
- [x] Console zones per preset, blacked out of the picture, snapshots, thumbnails and Assist's frames
- [x] Withhold the picture while the head moves, and refuse WebCodecs while zones exist
- [x] Tests: `test_privacy.py`, `test_ui_browser_privacy.py`
- [ ] Camera-side masks: needs a captured Protect message and a disposable camera (see `docs/camera-models.md`)

## Not in this list
- [x] `src/osprey` package layout (spec 002-python-package-cli)
- [x] Phase 5 health checks and setup wizard: shipped with discovery, adoption, Frigate config and health checks (see `specs/005-easy-setup/spec.md` and `docs/operator-ui.md`)
