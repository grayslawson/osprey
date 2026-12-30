// Where the idle patrol is and when it moves next. Read-only: it polls the patrol status and ticks the
// countdown on the client, so the number stays smooth between polls. The server sends next_move_at and as_of
// (both epoch seconds from the same clock), so a browser with a wrong clock still counts down correctly.
import { useEffect, useState } from "preact/hooks";
import { html } from "./html.js";
import { cameraPath, get } from "../api.js";
import { Icon } from "./icons.js";

const POLL_MS = 5000;

// The patrol body for one camera, refreshed every poll. null while loading, false when no patrol exists.
export function usePatrolStatus(camId) {
  const [status, setStatus] = useState(null);
  useEffect(() => {
    let live = true;
    const load = () => get(cameraPath(camId, "/sentry"))
      .then((body) => live && setStatus({ body, at: Date.now() }))
      .catch(() => live && setStatus(false));
    setStatus(null);
    load();
    const timer = setInterval(() => {
      if (document.visibilityState !== "hidden") load();
    }, POLL_MS);
    return () => { live = false; clearInterval(timer); };
  }, [camId]);
  return status;
}

function holdingText(state, config) {
  const hold = config && config.tracking_hold_sec ? Math.round(config.tracking_hold_sec) : 120;
  switch (state.holding_reason) {
    case "tracking": return `Holding: a person is being tracked (Frigate autotrack). The patrol resumes ${hold} s after the camera last moved.`;
    case "manual": return "Holding: the camera is in use (manual control). The patrol resumes when it is free.";
    case "assist": return `Holding: Assist is running a trial${state.hold_remaining_sec > 0 ? ` (${Math.round(state.hold_remaining_sec)} s left)` : ""}.`;
    case "error": return `Holding after an error${state.last_error ? `: ${state.last_error}` : "."}`;
    default: return "Patrol is off. Start it on the Patrol tab.";
  }
}

export function PatrolNow({ status }) {
  const [, setTick] = useState(0);
  const body = status && status.body ? status.body : null;
  const st = body && body.state ? body.state : null;
  const countdownActive = !!(st && !st.holding_reason && st.next_move_at && st.as_of);
  useEffect(() => {
    if (!countdownActive) return undefined;
    const timer = setInterval(() => {
      if (document.visibilityState !== "hidden") setTick((n) => n + 1);
    }, 1000);
    return () => clearInterval(timer);
  }, [countdownActive]);
  if (!st) return null; // loading, or this camera has no patrol
  const { state, config } = body;
  const holding = !!state.holding_reason;
  const points = config && config.points ? config.points : [];
  const current = points.find((p) => p.name === state.point);
  const dwell = current && current.dwell_sec ? current.dwell_sec : config ? config.interval_sec : null;
  const remaining = !holding && state.next_move_at && state.as_of
    ? Math.max(0, Math.round(state.next_move_at - state.as_of - (Date.now() - status.at) / 1000))
    : null;
  return html`<div class=${`patrol-now ${holding ? "is-holding" : ""}`} id="patrol-now">
    <${Icon} name=${holding ? "pause" : "route"} size=${18} />
    <div>
      <p class="patrol-now-main">
        ${holding ? holdingText(state, config) : html`
          <span>${state.point ? html`Patrol at <strong>${state.point}</strong>${dwell ? html` <span class="muted">(waits ${Math.round(dwell)} s)</span>` : null}` : "Patrol on, no move yet"}</span>
          ${state.next_point ? html`<span class="patrol-next">next <strong>${state.next_point}</strong>${remaining === null ? null
            : remaining > 0 ? html` in <time class="mono">${remaining} s</time>` : " now"}</span>` : null}`}
      </p>
      ${holding && state.point ? html`<p class="muted patrol-now-sub">Last at ${state.point}${state.next_point ? `, next ${state.next_point}` : ""}.</p>` : null}
    </div>
  </div>`;
}
