# Osprey Assist

Osprey Assist watches the camera's picture, spots glare, blur, bad exposure and
noise, and proposes a fix. You approve it in the console or in Home Assistant, or
you let Assist apply it within limits and undo it when it does not help. It is
optional, it is off until you switch it on, and it is a separate process, so the
controller does not depend on it.

It ships in the same image and wheel as Osprey. This release covers picture
quality. [Survey](survey.md) maps the whole scene and proposes presets and a patrol.
[Smart patrol](#smart-patrol) shifts dwell time towards the points where Frigate
sees things. [Follow-up](#subject-follow-up) zooms in on small, still subjects. Self-tuning presets work in a first form: see below.

## What it does

Assist looks at a snapshot when the patrol arrives at a view, every 10 minutes
while the camera is parked, when day turns to night, and when you press **Check
now**. For each view and for day and night separately it learns what normal looks
like, so it flags a view that is unusual for itself, not one that is merely dark.

| Problem | Typical first fix |
|---|---|
| Glare at night | Find a nearby view that avoids it, and suggest it as the patrol's night view |
| Glare by day | Lower `aeTargetPercent` one step, then `hdr` |
| Blur | A small zoom nudge. Measured on a G5 on 2026-11-30, a nudge of 0.02 or 0.1 did not restore a soft picture; it is kept as a cheap first try |
| Too dark | Raise `aeTargetPercent`, then `brightness` |
| Too bright | Lower `aeTargetPercent`, then `contrast` |
| Noise | Raise `denoise` |

The night glare fix is the one it was built for. On a G5 PTZ the infrared light
can bounce off a wall near the camera and wash out the picture. The camera
ignores `irLedLevel`, so Assist looks for a view a few percent of the pan or tilt
range away where the glare drops by at least half, and proposes saving it as
`<Name>Night` and using it at night.

Assist never sends `focusPosition`, `irLedLevel`, `irLedMode` or `wdr`. The camera
accepts them and ignores them, and Osprey refuses them from Assist's token.

## Turn it on

1. In `osprey.json`, enable the door Assist uses. Osprey creates the token on the
   next start:

   ```json
   {"assist": {"enabled": true}}
   ```

2. Write `osprey-assist.json`:

   ```json
   {"enabled": true}
   ```

3. Run Assist from the same image. In Compose, add the profile:
   `docker compose -f compose.release.yaml --profile assist up -d` (the `assist` service shares the state volume
   read-only for the token and keeps its own data in `assist-state`). Without a container:

   ```sh
   pip install "osprey-ptz[assist]"
   osprey assist run
   ```

In the Home Assistant app, switch on the `assist` option instead of steps 1 to 3;
see the app's documentation.

With nothing else set, Assist uses rules only, asks before every change, and sends
nothing off your network. The console gets an **Assist** tab once Osprey can
reach it.

Assist listens on `127.0.0.1:8090`. Keep it there. Osprey's console talks to it,
and its token is the only thing that protects it.

## Autonomy

Each capability has one of five levels. Set it in the console, in Home Assistant,
or in the config.

| Level | What happens |
|---|---|
| `off` | Nothing runs. |
| `observe` | Assist looks and logs what it would do. It writes nothing to the camera. |
| `suggest` | Assist tries the fix, takes an after picture, puts everything back, and waits for you. This is the default. |
| `act` | Assist applies safe changes itself, checks them, and reverts a bad one. Changes to presets or the patrol wait for you. |
| `auto` | Like `act`, and it may also add a night view and set it on the patrol, inside its budgets and with a revert. Turn that part off with `guardrails.structural_in_auto: false`. |

Every applied change is checked straight away and again after a minute and after
ten, each time the camera is at that view. It is reverted if the problem is not at
least 10% better, if something else got more than 10% worse, or if a judge model
says it looks worse. A reverted lever rests for 24 hours, and an undo you press
rests it for seven days.

A new night view that is reverted is removed from the patrol, and the saved
preset is left in place, because the Assist token cannot delete presets. Delete it
from the Presets tab if you do not want it.

## Self-tuning presets

`capabilities.presets.mode` (default `suggest`) lets Assist re-aim a preset. It is the last rung of the
glare ladder, and it only appears for a view that has had glare for days (at least 20 samples over 3 days or
more in the last 14, 60% of them glaring). Assist then probes up to eight aims within 3% of the pan and tilt
range, keeps the smallest one that cuts the glare by half, and files a suggestion with before and after
pictures. Nothing changes on the camera until you approve it (or until `auto`, which also allows structural
changes).

A preset recall does not apply the focus stored in the preset, so a re-aim cannot be judged by focus values.
Assist therefore measures sharpness at the old aim, at each
probe (after giving the camera time to refocus) and again after saving; a probe that is less than 90% as
sharp is not offered, and a saved preset that turns out less than 90% as sharp is put back to where it was
and the suggestion fails. Undo also puts the position back. Frigate zones drawn for the old aim will sit a
little off, which the suggestion says.

**Focus values are not trusted.** A preset recall (`go`) does not apply the stored focus, ISP `focusPosition` is ignored,
and the raw `focus` the camera reports does not reliably match the lens, so Assist makes no decision from it. The
before and after sharpness check is the only guard. See [Troubleshooting](troubleshooting.md#image-soft-for-hours-on-a-g5-ptz).

**Activity re-aim.** With the `frigate` block set up, Assist also remembers where in the picture Frigate sees people (moving
`person` events, score 0.6 or more) while the camera stands at a preset. When at least 30 sightings in 14 days, spread over
3 days or more, have a median more than 15% of the picture away from the middle, Assist files one suggestion a week for
that preset: re-aim by up to 3% of the range towards them. It is always a card to approve, at every level, and it passes
the same sharpness check. It needs `preset_aim` in `levers` (the default) and `capabilities.presets.mode` above `off`.

**Compose probe.** With the task `presets.compose` set up (a model, `send_frames: true`; off otherwise), Assist asks the model
once a week per preset how that view is framed: well framed, too much sky, too much ground, or the subject too far left or
right. Any answer but "well framed" becomes the same capped re-aim card (at most 3% of the range, towards the better
framing), which you approve and which passes the same sharpness check. It needs `preset_aim` in `levers` and
`capabilities.presets.mode` above `off`.

**New presets where Frigate looks.** With `survey.frigate` set up, Survey keeps a heat map of where Frigate sees events. Once a
week, if a 10 degree block of it has seen at least 10 recent events and no preset (and no pending suggestion) looks there,
Assist files one Survey proposal "Busy spot N" in the Survey tab. It is a pending proposal at every autonomy level: nothing is
saved on the camera until you apply it. Needs `capabilities.presets.mode` above `off`.

**Frigate zones on a re-aim.** A re-aim card says which Frigate zones Survey drew for that preset (it names up to four) and that
they will sit off until new ones are drawn. After you approve, Osprey proposes new zones for the preset, which you accept as
usual. With no zones known, the card carries the general note instead.

**`touch_focus`** (off until listed under `levers`) aims the camera's autofocus at a point in the middle of the frame
(`limits.touch_focus` `lo` to `hi`, 0.2 to 0.8) as the rung after the zoom nudge for a soft picture. A trial puts the camera
back to the preset. When you approve, the preset is saved only if the picture is at least as sharp as before;
otherwise the preset is left alone. Changing `touchFocusX`/`touchFocusY` did not restore a soft picture in the 2026-11-30 test.

## What it will not do

- It does not move the camera while Frigate is tracking (or within `guardrails.tracking_hold_sec`, default 120 seconds, of its last move), while a person holds the
  camera, while another producer has the movement lease, or while the camera is
  moving. Osprey enforces the first two again on every move.
- It keeps to budgets per camera: 6 moves and 6 setting changes an hour, 4 trials
  an hour, 2 night searches per night and 2 preset changes a day. A night search
  tries at most 8 offsets, none more than 4% of the pan or tilt range from the
  view.
- Model calls are counted once, by each provider's own budget (`max_calls_per_hour`, `max_calls_per_day`): `/status`
  shows `budgets.model_calls` as used and limit per day and `models.left` as what the hour and day caps still allow, summed
  over providers. The `model_calls` table is an audit log (it also counts survey and eval calls and survives restarts), so
  its totals can be higher.
- It keeps at most one open suggestion or unverified change per view.
- A lever that flips direction twice in six hours is frozen, and Assist asks you
  instead.
- More than 3 automatic setting changes to one view in an hour freezes that view:
  Assist drops to suggest for it, files its next suggestion with a notice, and
  thaws the view when the scene changes (day to night or back).
- It never edits `sentry.json`. A night view goes through the same API call the
  console uses.
- `quiet_hours` (for example `["22:00-06:00"]`) stops moves. Setting changes
  carry on; set `quiet_isp` to stop those too.
- The kill switch (the console toggle, the Home Assistant switch or `enabled:
  false`) stops Assist, releases the patrol and writes back the settings it
  changed. To cut Assist off from outside, turn off `assist.enabled` in
  `osprey.json` and restart Osprey: the token stops working.

The camera has no read-back for image settings, so Assist keeps a record of what
it wrote and assumes a default for a setting it has never written. If you change a
setting in Protect or elsewhere, Assist does not see it. Day and night profiles
are written again each time the patrol arrives at a view.

## Approving

**Console.** The **Assist** tab shows each waiting suggestion with the picture
before and after, the exact change, what to expect and how sure Assist is. Press
**Apply**, **Reject** with a reason (not a problem, wrong fix, looks worse, do not
touch this view) or **Snooze** for a day. Suggestions expire after 72 hours.

**Home Assistant.** With an MQTT broker, Assist adds a device under
`osprey/<device>/assist/` with discovery. Entities: an on and off switch, one mode
select for each capability (quality, smart patrol, follow-up, self-tuning presets and Survey), pending approvals, last decision, before and after images, **Approve
newest** and **Reject newest** buttons, a `Suggestion` event for automations, and
model calls today. Selecting `auto` over MQTT is refused unless you set
`notify.allow_auto_from_mqtt`. A command can only apply a suggestion that already
exists and passed every check.

```json
{"notify": {"broker": {"host": "192.0.2.5", "username": "assist", "password_file": "/run/secrets/mqtt"}}}
```

With two or more cameras, each camera also gets **Check**, **Start survey** and
**Survey status** entities (the unsuffixed **Start survey** button acts on the
first camera). Set `notify.ha_discovery_metrics: true` for a sharpness and a glare
sensor per camera and preset, to graph in Home Assistant; they are off by default
because they add two entities for every preset.

**Approve from your phone.** Import the blueprint
`homeassistant/blueprints/automation/osprey/assist_approve.yaml` (in Home
Assistant: Settings, Automations, Blueprints, Import Blueprint, paste its
GitHub URL). Pick the `Suggestion` event, the `Pending approvals` sensor, the two
buttons and your phone. Each new suggestion arrives as a notification with
**Approve** and **Reject**; the buttons act on the suggestion Assist has waiting.

**ntfy.** Set `notify.ntfy` with a `url` and `topic` for a phone message that
links to the console. Pictures attach only with `attach_frames: true`.

## Models

Each task picks how it decides, in `tasks`:

| Mode | Meaning |
|---|---|
| `rules` | Local rules only. The default until you add a provider. |
| `model` | The model decides. Rules still check its answer against the picture's numbers. |
| `both` | Both run. If they name different problems, `on_disagree` says whether the rules win, the model wins, or nothing happens (`log`, the default). |

The quality tasks are `quality.diagnose` (what is wrong, and which fix) and
`quality.judge` (is the after picture better). Survey adds `survey.label`
and `survey.change`; see [Survey](survey.md#model-tasks). `presets.compose` is the framing probe for
[self-tuning presets](#self-tuning-presets). A model answer that fails
validation is logged and the rules decide, so a bad reply cannot change the
camera.

A provider is one of two kinds:

- `chat`: an OpenAI compatible `/chat/completions` endpoint. It returns JSON that
  Assist validates.
- `decisions`: OpenRouter style decision models. Assist sends the context and
  typed questions (`choice`, `noul`, `score`) and reads back probabilities.
  The confidence of a choice is its probability.

```json
{
  "providers": {
    "gateway": {"kind": "decisions", "base_url": "http://litellm.lan:4000", "path": "/decisions",
                "api_key_file": "/run/secrets/assist-llm", "allow_frames": true}
  },
  "tasks": {
    "quality.diagnose": {"mode": "both", "provider": "gateway", "model": "liquid/d1.2", "send_frames": true},
    "quality.judge": {"mode": "model", "provider": "gateway", "model": "liquid/d1.2", "send_frames": true}
  }
}
```

A provider can also carry `extra_body`, an object merged into every request, for example
`{"provider": {"data_collection": "deny"}}` for OpenRouter, and `private`, which says the pictures
stay private (the shared library carries it; Osprey does not act on it).

The providers, the task settings (`mode`, `provider`, `model`, `send_frames`, `min_confidence`,
`threshold`, `fallback`) and Survey's labelling come from the shared library
[raptor-vision](https://github.com/grayslawson/raptor-vision), carried in `src/osprey/third_party/raptor_vision/`
(see [Survey](survey.md#scene-layer)). Assist adds `on_disagree` and `explain` to a task, and the
quality tasks' own questions. For Survey a chat provider with `fallback` models is the recommended
setup: see [the recommended `survey.label`](survey.md#model-tasks).

A picture leaves the machine only when the provider has `allow_frames: true` and
the task has `send_frames: true`. A private address does not count: a gateway on
your LAN can forward to a cloud model. Without both, the model sees only numbers
and a map of where the bright areas are. Each provider has hourly and daily call
limits (`max_calls_per_hour`, `max_calls_per_day`), and past them Assist uses the
rules.

The decisions path is the one a gateway exposes. The request body follows
OpenRouter's alpha decisions API. It has been checked against a stub and against
how other code in this setup calls the API, not against every decision model.

### One model per question

A bake-off on real G5 frames found that no one model is best at everything, and that a decision
model beats the local rules for glare and blur. So glare, blur and the choice of fix are separate
tasks, each with its own model, threshold and fallbacks:

```json
{
  "tasks": {
    "quality.glare":  {"mode": "model", "provider": "gateway", "model": "typesafe/jev-1.13", "threshold": 0.57,
                       "send_frames": true, "fallback": [{"model": "perplexity/pplx-decider-v1.3:free", "threshold": 0.37}]},
    "quality.blur":   {"mode": "model", "provider": "gateway", "model": "perplexity/pplx-decider-flash-v1.3:free",
                       "threshold": 0.6, "send_frames": true, "fallback": [{"model": "liquid/d1.2-ultra", "threshold": 0.5}]},
    "quality.action": {"mode": "model", "provider": "gateway", "model": "cloudflare/clef-flash", "send_frames": true}
  }
}
```

- The glare and blur models answer a yes or no, and the answer counts when its probability reaches
  `threshold`. Probabilities are not comparable between models, so every model has its own number.
  If a model fails, the next in `fallback` is asked, and if all fail the rules decide.
- A model that answers instead of a rule overrules the rule: a glare rule that fires on a frame the
  model calls clean does not start a suggestion. Exposure and noise stay with the rules, because the
  decision models over-called them on ordinary night infrared frames.
- `quality.action` picks the fix from a list. If it says nothing is worth doing, or to wait because the
  camera is moving, Assist logs the problem and proposes no change. Otherwise it picks the matching
  step of the usual order for that problem.
- After a change, the same glare or blur model scores the before and after pictures, and the change counts as
  better when the probability drops by at least 0.10.
- Each request carries all the bake-off's questions and its exact wording, so the thresholds apply. Do not
  reuse the thresholds with another model without running `osprey assist eval`.

### Compare models

`osprey assist eval` scores a task on frames you have labelled. Put the frames and
a `cases.json` in a folder:

```json
[{"id": "porch-1", "file": "porch-1.jpg", "scene": "NIGHT", "preset": "BackPorch", "label": "glare"},
 {"id": "yard-1",  "file": "yard-1.jpg",  "scene": "DAY",   "preset": "Yard",      "label": "ok"}]
```

```sh
osprey assist eval --cases ./cases --mode rules
osprey assist eval --cases ./cases --mode model --provider gateway --model liquid/d1.2 --send-frames --out run.json
```

Labels are `glare`, `blur`, `under`, `over`, `noise` or `ok`. For `quality.judge`
use `{"before": "a.jpg", "after": "b.jpg", "problem": "glare", "label": "after"}`
and `--task quality.judge`. The output is accuracy next to the rules baseline, the
share of replies Assist could use, latency (median and 95th percentile), cost and
tokens. `osprey assist replay` builds the cases from the suggestions you approved
or rejected.

## Data and privacy

Assist keeps its own state directory (`/var/lib/osprey-assist` in the container),
mode 0700 with files 0600. Osprey never reads it.

| Data | Kept |
|---|---|
| Quality and trial frames | 14 days |
| Follow-up frames | 3 days |
| Frames of a waiting or recently settled suggestion | until 7 days after it is settled |
| Metrics samples | 90 days |
| Decisions, outcomes and feedback | 365 days |
| Baselines, lever statistics and profiles | until you purge |
`storage.max_frames_mb` (default 2048) removes the oldest frames first. Change any
of these under `storage`.

`storage.frame_store_px` (default 1280) is how wide a stored frame may be. A frame
from a 4K camera is scaled down to that width before it goes on disk; the picture
Assist measures is the full-size one, so this only affects the stored copies.

`osprey assist purge --yes` or **Forget everything** in the console deletes the
frames, the log and what it learned. Your settings stay.

Prompts are not logged unless you set `privacy.debug_prompts`. Names of presets are sent to a model unless you set
`privacy.redact_names`. Keys come from a file or an environment variable and are
never logged.

## Learning from your answers

Every Approve and Reject becomes an example: the problem, the change, your reason and the picture
measurements at the time. The next time Assist asks a model what is wrong at a view, it sends the
closest examples (the same view first) as text, so the model sees what you accepted and refused.
The pictures of those examples go along too, but only to a model that may see the current picture (the provider's
`allow_frames` and the task's `send_frames`, as for any frame) and only while the example's picture is still kept (pinned ones always are). At most `storage.max_exemplars` (50) are kept per camera, the oldest
going first. Pin one to keep it and its picture for good: `POST /exemplars/<id>/pin` (and `/unpin`) on
Assist's API, listed by `GET /exemplars`. Forgetting your data also forgets the examples.

## What was not verified on hardware

The ISP settings have no read-back and their ranges differ by model. The step
sizes and limits for `aeTargetPercent`, `brightness`, `contrast`, `sharpness`,
`denoise` and `hdr` are cautious defaults, and the assumed starting values are
guesses. `touch_focus` is off, and `gain` and `shutter` carry narrow limits that you can widen
under `capabilities.quality.limits`. Run Assist in `observe`, then in `suggest`,
on your camera before you trust `act`.

## Reference

Every key in `osprey-assist.json`; unknown keys are an error.

| Key | Default | |
|---|---|---|
| `enabled` | `false` | Master switch. The console and Home Assistant can also change it. |
| `osprey.url`, `osprey.token_file`, `osprey.cameras` | `http://127.0.0.1:8000`, `/var/lib/osprey/assist-token`, `["default"]` | How Assist reaches Osprey. |
| `listen.bind`, `listen.port` | `127.0.0.1`, `8090` | Assist's own API. |
| `listen.link_token_file` | none | A second bearer token for a read-only peer such as Kestrel. It may call only `GET /arrival` and `GET /survey/frigate.json`; every other route and method answers 403 `forbidden_scope`. The console's `assist-token` still reaches everything. |
| `capabilities.quality.mode` | `suggest` | The autonomy level. |
| `capabilities.quality.problems` | all five | Which problems to look for. |
| `capabilities.quality.levers` | see below | Which levers it may use. |
| `capabilities.quality.limits` | `{}` | `{"lever": {"lo", "hi", "step", "default"}}` overrides. |
| `capabilities.quality.periodic_min` | `10` | Minutes between checks while parked. |
| `capabilities.quality.settle_sec`, `isp_settle_sec` | `3`, `4` | Wait after a change, and after an ISP change, before the camera is measured. |
| `capabilities.quality.fire_thresholds` | `{}` | `{"problem": value}` thresholds that override the built-in ones. |
| `capabilities.quality.verify_after_sec` | `[60, 600]` | When to re-check an applied change. |
| `capabilities.quality.min_gain`, `max_regress` | `0.10`, `0.10` | Better by this much to keep, worse by this much to revert. |
| `capabilities.survey.mode` | `suggest` | The autonomy level for [Survey](survey.md). |
| `survey.*` | see [Survey](survey.md#settings) | Grid, budgets, schedule and Frigate. |
| `capabilities.presets.mode` | `suggest` | The autonomy level for [self-tuning presets](#self-tuning-presets). |
| `capabilities.patrol.*` | `observe` | See [Smart patrol](#smart-patrol). |
| `capabilities.followup.*` | `off` | See [Subject follow-up](#subject-follow-up). |
| `guardrails.*` | see above | `moves_per_hour`, `isp_writes_per_hour`, `trials_per_hour`, `probe_sessions_per_night`, `max_probe_offsets`, `max_offset_frac`, `preset_changes_per_day`, `structural_in_auto`, `tracking_hold_sec`, `pending_expire_hours`, `quiet_hours`, `quiet_isp`. |
| `providers`, `tasks` | none, rules | See Models. |
| `notify.*` | MQTT on | `mqtt`, `mqtt_frames`, `ha_discovery`, `ha_discovery_metrics`, `discovery_prefix`, `base_topic`, `device`, `broker`, `allow_auto_from_mqtt`, `ntfy`. |
| `storage.*` | see Data | `dir`, `frame_store_px`, `frames_days`, `followup_frames_days`, `samples_days`, `decisions_days`, `max_frames_mb`, `max_exemplars`. |
| `frigate.*` | none | `camera_map` (Osprey camera to Frigate camera; used in preset events) and Frigate's MQTT login. |
| `privacy.*` | off | `redact_names`, and `debug_prompts`: write every prompt and model reply, without pictures, to `prompts.jsonl` in the state directory (5 MB, then one rolled copy). It covers Survey's labeller too. Off by default; the file holds preset names and scene text, so turn it on to debug and off again. |

Default levers: `aeTargetPercent`, `brightness`, `contrast`, `sharpness`,
`denoise`, `hdr`, `zoom_nudge`, `night_view`, `gain`, `shutter` and `preset_aim` (the re-aim of a preset; it also needs `capabilities.presets.mode` above `off`).

`gain` and `shutter` are the last rungs of their ladders (dark night picture, too bright
picture, soft picture, noise), and their default limits are narrow: gain 0 to 30 in steps of
5, shutter 60 to 480 in steps of 60. The camera accepts far more; widen them under
`capabilities.quality.limits`. Their starting values are assumed, because the camera cannot
be read back, and each plan says so. `icrSensitivity` (30 to 70, steps of 10, the last rung
for a dim daytime picture) and `touch_focus` are off until you list them under `levers`;
`touch_focus` aims the autofocus and is saved only if the picture is no softer
(see [self-tuning presets](#self-tuning-presets)).

Set `OSPREY_ASSIST_CONFIG` to use a config file somewhere else.

## Frigate events and the gate

Add a `frigate` block and Assist listens to Frigate over MQTT. Give it a login of its own on the
broker (read access to `frigate/#` is enough); it never reuses the login Frigate or Home Assistant use.

```json
{"frigate": {"mqtt": {"host": "broker.example", "username": "osprey_assist", "password_file": "/run/secrets/assist-mqtt"},
             "camera_map": {"default": "driveway_ptz"}}}
```

`host`, `port` and `tls` default to `notify.broker`; the login does not. Other keys: `mqtt.topic_prefix`
(`frigate`), `detect_size`, `gate_on_events` (`true`), `event_fresh_sec` (`30`), `active_max_sec` (`600`).

Assist reads `frigate/events` and `frigate/<camera>/ptz_autotracker/active`, and stays still
(no moves, no setting changes) while:

- Osprey saw a Frigate move less than the **tracking hold** ago. The hold is the longer of
  `guardrails.tracking_hold_sec` and the patrol's own `tracking_hold_sec`, so Assist and the patrol yield for the
  same time;
- Frigate's autotracker is tracking, or stopped less than the hold ago (Frigate returns the camera to its
  preset on its own timer);
- a Frigate event on the camera is in progress, was updated in the last `event_fresh_sec`, and is not
  stationary (a parked car does not count);
- a person is controlling the camera, another producer holds the lease, or it is a quiet hour.

If the feed is down Assist falls back to Osprey's own signals. `GET /status` shows the feed under `frigate`.
A missed "off" cannot hold Assist back for longer than `active_max_sec`.

## Smart patrol

Smart patrol learns which patrol points earn their time and lets the busy ones stay a little longer. It
uses no model and needs the `frigate` block above, because it counts Frigate events.

How it works: each patrol point is an option, and its payoff is weighted Frigate events per minute spent
there, kept separately for day or night, for each four hour block of the day, and for weekday or weekend, and
faded with a 14 day half-life. Each cycle it draws a plausible rate for every point (Thompson sampling) and
splits the cycle's dwell time by those rates. The cycle keeps its configured length, every point is still
visited every cycle and keeps at least `min_dwell_sec`, and no point moves more than `max_change_per_cycle`
(50%) from its configured dwell. An event counts for the point the camera was parked at when it began; events
during travel, while Frigate's autotracker holds the camera (see the tracking hold above), while a person holds
it or during a hold are counted against no point.

| Level | What happens |
|---|---|
| `observe` (default) | The schedule it would use is logged (`GET /patrol`, last 100 cycles). Nothing is sent to the camera. |
| `suggest` | As `observe`, plus one card a day, "Patrol schedule for the next day". Approving it runs the schedule as in `act` for 24 hours. A day with changes under 10% makes no card. |
| `act`, `auto` | Each cycle's schedule goes to the patrol as a dwell override that expires after two cycles, so it ends by itself if Assist stops. |

Settings under `capabilities.patrol`: `mode`, `labels` (Frigate label to weight, default person 1.0, car 0.5,
dog 0.3), `min_score` (0.5), `min_dwell_sec` (10), `half_life_days` (14), `max_change_per_cycle` (0.5).
Rejecting the daily card means "not that": the points it would have shortened keep their configured dwell for
seven days (the `keep` floor in `GET /patrol`), and the points it would have lengthened may still grow.
Turning Assist off, or the kill switch, clears the override. The configured patrol is never edited.

## Subject follow-up

When Frigate sees a small, still subject (a parked car, a package, a person standing far off), follow-up
turns the camera to it, zooms in, keeps one frame, and goes back to the preset it left. It is **off by
default** and needs the `frigate` block, including `detect_size` for the Frigate camera, so it can tell how
big the box is.

It follows up only when all of these hold; it never takes a subject away from Frigate's autotracker:

- the label is in `labels` (default person only; add `car`, `package` and others yourself) and the score is at least `min_score` (0.7);
- the box fills less than `max_box_frac` of the frame (0.02);
- the subject is stationary in Frigate, or moves slower than `slow_frac_per_sec` (0.01 of the frame per second);
- Frigate has had `min_event_age_sec` (4) to start tracking it, and Frigate's autotracker is not tracking and
  stopped more than the tracking hold ago (the gate above, so it also covers a subject Frigate tracked and then
  lost); no other moving Frigate event is on the camera;
- the camera is at a saved preset to return to, nothing else holds it, and the budgets allow it: `per_hour`
  follow-ups (4) and two moves from `guardrails.moves_per_hour` each.

It aims at the box centre (`POST /ptz/center`) and zooms by a share of the zoom range sized for the box
(`zoom` 0.3 for a subject that needs about 8 times magnification, never more than `max_zoom`), waits
`settle_sec`, saves the frame under the follow-up retention (`storage.followup_frames_days`, 3), and goes back.
The whole trip is meant to fit in `max_away_sec` (20). If Frigate or a person takes the camera on the way,
Assist abandons the trip without returning and leaves the return to Frigate's own `return_preset`.

Optionally the task `followup.grade` asks a vision model (the middle of the frame only, `crop`) whether the
frame is good enough to identify the subject. A poor grade makes the next trip for that preset and label zoom
closer and makes the size limit for that label stricter; a good one loosens it. Without a model there is no
grade. Frames reach a model only with the same two opt-ins as every other task.

`observe` and `suggest` write "would follow up" to the log (`GET /followup`); a trip is over in seconds, so
`suggest` has nothing to wait for. `act` and `auto` do it. Not yet checked on a real camera: how far the zoom
step really magnifies on your lens.

## Preset events

When the camera settles at a preset, Assist announces it: `Engine.on_arrival`, MQTT
`<base_topic>/<device>/assist/<camera>/preset_arrival`, and `GET /arrival` on Assist's API (last event per camera).
Fields: `camera`, `frigate_camera`, `preset`, `previous`, `scene`, `reason` (`patrol`, `manual`, `scene`), `ts`
and `seq`, which rises by one per camera so a poller can spot a missed event. `preset_changed` (`preset`, `reason`,
`seq`) is sent when a preset's pose is edited.

## Core hooks

Osprey itself provides what Assist needs, and you can use these without Assist.

- **A day or night signal.** `scene` is in the state document, in the `ptz` event and in
  the MQTT `state/ptz` message.
- **A lowest priority for Assist.** Its moves rank with the patrol's. A person
  holds it off, Frigate takes the camera from it, and it never starts a manual
  hold. A move that a person's hold dropped is refused, not reported as done.
- **A token for Assist.** It is a bearer token, not a console login. It can call
  a short list of routes, and for ISP it can change only a short list of
  settings. See the [API](api.md#osprey-assist-routes).
- **A patrol hold and dwell override.** They expire on their own and neither is
  saved. See [Sentry](sentry.md#pausing-and-reshaping-the-patrol-at-runtime).
- **A console door.** `/api/v1/assist/...` forwards the console's requests to
  Assist once you are signed in.
- **A night view menu** on each patrol position in the console.

The token file is created readable only by its user and is never changed by a
restart. Delete it and restart Osprey to rotate it. Set `assist.enabled` back to
`false` (and unset `OSPREY_ASSIST_TOKEN_FILE`) to close the door. `scopes` in the
`assist` block limits the token: `quality` covers reading, moving, going to
presets, ISP and the patrol hold, and `presets` adds saving presets and setting a
patrol point's night view, and `patrol` adds rewriting the patrol's points and
deleting a preset, which Survey needs. All three are on by default.
