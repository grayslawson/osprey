import { html } from "./html.js";
import { snapshot } from "../store.js";

// Who has the camera right now, from the state document's assist_signals. Text first, colour second.
export function leaseState(signals) {
  if (!signals) return null;
  const owner = signals.lease_owner;
  const manual = Number(signals.manual_hold_remaining_sec || 0);
  const patrolHold = Number(signals.patrol_hold_remaining_sec || 0);
  const tracking = signals.auto_active_age_sec;
  if (owner) return { tone: "warn", text: `In use by ${owner}` };
  if (manual > 0) return { tone: "warn", text: `Hand control, ${Math.ceil(manual)} s` };
  if (tracking !== null && tracking !== undefined && Number(tracking) < 15) return { tone: "warn", text: "Frigate is tracking" };
  if (patrolHold > 0) return { tone: "warn", text: `Patrol paused, ${Math.ceil(patrolHold)} s` };
  return { tone: "ok", text: "Camera free" };
}

export function LeasePill() {
  const state = snapshot.value ? leaseState(snapshot.value.assist_signals) : null;
  if (!state) return null;
  return html`<span class="pill tone-${state.tone}" role="status" title="Who is moving the camera right now">
    <span class="dot" aria-hidden="true"></span>${state.text}</span>`;
}
