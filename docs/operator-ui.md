# Operator console

Osprey serves a browser app at `/` on the ONVIF port (8000 by default). It
needs an admin password; see [authentication](authentication.md). The app
has no build step. Preact, htm and signals are vendored under
`src/osprey/web/vendor` with pinned versions, licences and checksums, and nothing
loads from a CDN.

## Routes

| Path | What it is |
|---|---|
| `/` | The app. Redirects to `/setup` while setup is pending. |
| `/cameras/{id}/` | The app, opened on one camera. |
| `/legacy` | The older server-rendered console. |
| `/api/v1/...` | JSON API. See the [API reference](api.md). |
| `/api/v1/events?camera={id}` | Server-sent events: `state`, `ptz`, `streams`, `health`, `preset`, `adoption`, `log`, `session`. |

The app opens on **Overview**, then has **Live**, **Health**, **Logs**, **Settings** and
**Patrol**, plus **Assist**, **Insights** and **Survey** when Assist is enabled (and **Cameras** with two or more cameras).
The Health and Assist tabs show a count of what needs you. At phone width the tab bar scrolls sideways when the tabs do not all fit: a fade at an edge shows there are more tabs that way, and the current tab is brought into view. It works at phone width, follows the system light or dark theme
(the header button overrides it), and does not rely on colour alone to show
status.

## Overview

The home page answers "is everything OK, and what needs me?". A banner says **Everything is OK**, **Working, with things to look at** or
**Something needs fixing**. Under **Needs you** each item says what is wrong and has a button for it: failing health checks
(with **Recover PTZ** when that helps), Assist suggestions waiting for a decision, and presets whose sharpness has fallen. Below that
are the latest picture, who has the camera, the patrol, Assist, and a sharpness line per preset for the last week. A new install also
shows **Get started** (save a preset, set up a patrol, give Osprey Frigate's address). The page only reads; nothing on it moves the camera.

## Camera free pill and Cameras

The header shows who has the camera: **Camera free**, **In use by …** (the patrol or Assist holds the movement
lease), **Hand control, N s** after a person moved it, **Frigate is tracking**, or **Patrol paused, N s** while
Assist runs a trial. It reads the selected camera's state, so it follows the camera switch.

With two or more cameras a **Cameras** tab shows one tile each (a picture refreshed every 10 seconds, the name and
the PTZ state). **Open** selects that camera on Live.

## Live

- Click or tap the picture to centre on that point. This needs a
  field-of-view calibration for the camera model, which only the G5 PTZ has.
- Drag to pan; releasing stops the camera.
- Scroll or pinch to zoom.
- Use the joystick or the arrow buttons. The step slider sets how far one
  press moves.
- Keys: arrows or W A S D pan while held (Shift is faster), `+` and `-` zoom,
  `H` goes home, Space stops, `1` to `9` go to presets, and `?` lists them
  all.
- The PTZ health card explains an unknown motor state and offers
  **Recover PTZ**.

Presets are managed on the same tab. You can save the current view as a new
preset, update one to the current view, go to one, or delete one after
confirming. Each preset shows a thumbnail from when it was last saved.

The picture is live video, and any number of tabs (up to eight) can watch it.
The console tries two ways, in this order:

1. **WebCodecs.** The browser decodes the camera's own H.264 stream, sent over a
   WebSocket at `/api/v1/cameras/{id}/live`. Nothing is re-encoded, so it is
   full resolution and light on the host. It needs a browser with WebCodecs
   (current Chrome, Edge, or Safari) and a track set to `h264` in Settings.
2. **Picture preview.** One FFmpeg per camera makes a small 5 frames a second
   stream of pictures and every viewer shares it. It needs FFmpeg on the host
   and works with H.265 tracks and older browsers.

If neither works the console shows a snapshot that refreshes every five seconds.
The WebSocket only accepts a request from the page itself (the `Origin` must
match the host), and a slow viewer skips to the next keyframe instead of
slowing anyone else.

There is no go2rtc option: WebCodecs does the same job without another service.

## Patrol

Configure and watch the [sentry patrol](sentry.md#operator-console) for the
selected camera.

## Assist tab

The Assist tab appears only when Assist is enabled for this install. It talks to
the Assist process through Osprey, so it needs no separate sign-in. If Assist
does not answer, the tab says so and offers a retry.

The header has the master switch and a Check now button. Waiting for you lists
each suggested change with the before and after frames, what will change, what
to expect and any warning. You can apply it, reject it with a reason, or snooze
it for 24 hours. The glare toggle draws a 12 by 8 grid over the before frame.

Capabilities has one row per capability with Off, Observe, Suggest, Act and
Auto. Auto asks you to confirm first. A capability that is not built yet is
disabled and says so. The budgets show what Assist has used this hour. The
Decisions table can be filtered by status, expands to show frames, metrics and
the revert reason, and offers Undo on applied and kept changes. Forget
everything deletes all saved frames and learning after you confirm. The tab
refreshes every 10 seconds while it is visible.

## Insights tab

Beside the Assist tab, for the selected camera. Over a day, week or month it shows
each preset's share of Assist's samples, with a sharpness line and a glare line
(the number beside each is the latest value), then, for each patrol point, how many visits it had and how long the camera stayed (a line of seconds parked, with
the total beside it), then the model calls, cost and
average time per task and model, calls and failures by day, and how many
suggestions ended in each state. It is read-only and refreshes every minute. A
preset that was not sampled in the window is left out, and a gap in a line means
no sample in that stretch. With rules only, the model section stays empty.

## Privacy zones

The Live tab has a **Privacy zones** card. Go to a saved preset, drag a rectangle on the picture, name it
and press **Save zones**. Osprey then blacks that rectangle out of everything it shows or hands to others:

- the console's live picture, its snapshots and the preset thumbnails;
- the frames Assist reads, and so anything Assist sends to a model.

What stays visible: **the camera, ONVIF and RTSP still carry the whole picture**, and Frigate records and
detects on it. Osprey does not write masks to the camera (its firmware has no message Osprey knows for them,
see [camera models](camera-models.md#privacy-zones)). Frigate gets a mask only when you say yes, below.

A zone belongs to the preset it was drawn at and applies while the head is at that preset (within 2% of the
travel). While the head moves, and any zone exists, the console shows nothing instead of a picture that might
include the area. Once any zone exists, live video uses the filtered picture preview, not WebCodecs, because
encoded video cannot be edited. Without FFmpeg on the host a zone cannot be saved, and a picture that cannot
be hidden is withheld.

Zones are kept in `privacy.json` in the state directory.

### Frigate masks (asked first, every time)

With Assist and a Frigate writer set up, the card also offers each zone to Frigate as a privacy mask (a motion mask, so
Frigate stops detecting there). Nothing is written until a person approves:

- **Kestrel present** (`survey.frigate.offer_url`, `offer_token_file`, `camera` in Assist's config): Osprey posts the zones to
  Kestrel's `POST /api/privacy-offers`; Kestrel keeps them as a proposal you approve in its own UI. A zone you delete is sent
  as a retraction, which Kestrel offers as an approval-only removal of the mask.
- **No Kestrel, Osprey is the writer** (`survey.frigate.writer: osprey` and `camera`): the card shows **Write to Frigate** and
  **Not now**. Writing goes through the shared raptor-vision writer (config backup, version check, locked config untouched,
  read-back). Deleting a zone asks the same way before the mask is removed. **Not now** is remembered until the zone changes.

Two limits, shown on the card: a mask hides nothing in Frigate's recordings, and it is fixed to the picture, so on a moving
camera it covers the same part of the picture at every preset. Osprey's own blackout stays and is what hides the area in Osprey.
Moving, resizing or renaming a zone makes a new zone: the old mask is retracted and the new one offered.

## Backup and restore

Settings has **Download backup** and **Restore from a backup file**. The file holds each camera's
presets with their focus values, the patrol, and Assist's switches, modes, learned profiles,
baselines and Survey's heat map. It holds no passwords, tokens or pictures. Assist's exemplars (they point at saved frames), log of
decisions, frames and Survey runs are not included.

Choosing a file only checks it and lists what it would write. Restore then:

1. keeps what it is about to replace in `backups/pre-restore-<time>.json` in the state directory
   (the last ten are kept);
2. writes the presets to the camera, then the patrol, then Assist's state in one database
   transaction;
3. undoes every step if one fails, for example when the camera refuses a preset.

Presets in the file overwrite the same slots. Presets in other slots stay. Cameras in the file that
this install does not have are skipped and listed.

## Health, Logs and Settings

**Health** lists checks for adoption, the PTZ channel, motor state, the
watchdog, the Frigate connection and ONVIF authentication (see
[PTZ health](ptz-health.md)). **Logs** shows a live, redacted tail of recent
log records, filterable to warnings or errors. **Settings** shows the camera's
model and firmware, lets you change each track's codec, and holds the
[Frigate URL](frigate-connection.md).

## Home Assistant ingress

Every URL in the app is relative, so it works under Home Assistant's ingress
path. Cookies and CSRF tokens follow that path. See
[authentication](authentication.md#home-assistant-ingress).

## Checking the vendored files

```sh
python3 scripts/verify-web-vendor.py          # offline: checksums and file list
python3 scripts/verify-web-vendor.py --fetch  # also re-download the npm tarballs
```

`make test` runs the offline check.

## Not yet built

the redesigned setup wizard. The wizard already finds and adopts cameras and checks health
([easy setup](../specs/005-easy-setup/tasks.md)); only a new look is open, and no design exists yet. See
[the spec](../specs/002-operator-web-ui/spec.md).
