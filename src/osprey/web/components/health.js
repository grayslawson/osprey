import { html } from "./html.js";
import { Badge, DOCS, Empty } from "./common.js";
import { Icon } from "./icons.js";
import { act } from "../actions.js";
import { cameraPath, post } from "../api.js";
import { cam, snapshot } from "../store.js";

const TONE = { ok: "ok", warn: "warn", bad: "bad" };
const STATUS = { ok: "OK", warn: "Warning", bad: "Problem" };
const ORDER = { bad: 0, warn: 1, ok: 2 };
const ACTIONS = {
  recover: ["Recover PTZ", (c) => post(cameraPath(c, "/ptz/recover"))],
  home: ["Go to Home", (c) => post(cameraPath(c, "/ptz/home"))],
};
const ICON = { ok: "check", warn: "alert", bad: "x" };

export function HealthPage() {
  const state = snapshot.value;
  const checks = state && state.health ? [...(state.health.checks || [])].sort((a, b) => (ORDER[a.status] ?? 1) - (ORDER[b.status] ?? 1)) : [];
  const problems = checks.filter((c) => c.status === "bad").length;
  const warnings = checks.filter((c) => c.status === "warn").length;
  const tone = problems ? "bad" : warnings ? "warn" : "ok";
  return html`
    <section aria-labelledby="health-title" class="stack">
      <div class="card-head"><h2 id="health-title">Health</h2><a href=${`${DOCS}troubleshooting.md`} target="_blank" rel="noopener">Troubleshooting guide</a></div>
      ${!state ? html`<p class="boot" role="status">Waiting for the first state…</p>` : checks.length === 0
        ? html`<${Empty} title="No checks have run yet">Checks appear a few seconds after Osprey connects to the camera.</${Empty}>`
        : html`
          <p class=${`alert tone-${tone}`} role="status">
            <${Icon} name=${ICON[tone]} /> ${problems ? `${problems} problem${problems === 1 ? "" : "s"} to fix` : warnings ? "No problems" : "All checks pass"}${warnings ? `, ${warnings} warning${warnings === 1 ? "" : "s"}` : ""}.${problems || warnings ? " Each check says what it means and what to do." : ""}</p>
          <ul class="checks card">
            ${checks.map((check) => {
              const t = TONE[check.status] || "warn";
              return html`<li key=${check.id} class=${`check-row tone-${t}-edge`}>
                <div class="row">
                  <strong>${check.label}</strong>
                  <${Badge} tone=${t}>${STATUS[check.status] || check.status}</${Badge}>
                </div>
                <span>${check.detail}</span>
                ${(check.actions || []).length
                  ? html`<div class="row">${check.actions.filter((a) => ACTIONS[a]).map((action) => html`
                      <button type="button" key=${action}
                        onClick=${() => act(ACTIONS[action][1](cam.value), (r) => r.message || `${ACTIONS[action][0]} requested.`)}>
                        ${ACTIONS[action][0]}</button>`)}</div>`
                  : null}
              </li>`;
            })}
          </ul>`}
    </section>`;
}
