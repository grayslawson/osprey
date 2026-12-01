import { html } from "./html.js";
import { toasts } from "../store.js";
import { Icon } from "./icons.js";

export const TONE_LABEL = { ok: "OK", warn: "Warning", bad: "Problem", muted: "Unknown" };

// Status is always shown as text next to colour (WCAG 1.4.1).
export function Badge({ tone = "muted", children }) {
  return html`<span class="pill tone-${tone}"><span class="dot" aria-hidden="true"></span>${children}</span>`;
}

export function toneForPtz(status) {
  if (status === "UNKNOWN") return "bad";
  if (status === "MOVING") return "warn";
  if (status === "IDLE") return "ok";
  return "muted";
}

export const PTZ_LABEL = {
  IDLE: "Idle",
  MOVING: "Moving",
  UNKNOWN: "Unknown",
  UNAVAILABLE: "Not available",
};

export function Card({ title, actions, children, id, class: extra = "" }) {
  return html`
    <section class=${`card ${extra}`.trim()} aria-labelledby=${id}>
      <div class="card-head">
        <h2 id=${id}>${title}</h2>
        ${actions}
      </div>
      ${children}
    </section>`;
}

export function Toasts() {
  return html`
    <div class="toasts" role="status" aria-live="polite">
      ${toasts.value.map((t) => html`<div class="toast tone-${t.tone}" key=${t.id}>${t.message}</div>`)}
    </div>`;
}

export function Loading({ children }) {
  return html`<p class="boot" role="status">${children || "Loading…"}</p>`;
}

export const DOCS = "https://github.com/grayslawson/osprey/blob/main/docs/";

// "3 min ago" from epoch seconds or an ISO string; empty when unknown.
export function ago(value, now = Date.now()) {
  if (value === null || value === undefined || value === "") return "";
  const ms = typeof value === "number" ? value * 1000 : Date.parse(value);
  if (Number.isNaN(ms)) return "";
  const sec = Math.max(0, Math.round((now - ms) / 1000));
  if (sec < 45) return "just now";
  if (sec < 3600) return `${Math.round(sec / 60)} min ago`;
  if (sec < 86400) return `${Math.round(sec / 3600)} h ago`;
  return `${Math.round(sec / 86400)} d ago`;
}

// Inline help for jargon: a small disclosure button that opens a plain sentence and an optional doc link.
export function Help({ term, children, doc }) {
  return html`<details class="help">
    <summary aria-label=${`What is ${term}?`}><${Icon} name="help" size=${16} /></summary>
    <div class="help-body" role="note">${children}${doc ? html` <a href=${DOCS + doc} target="_blank" rel="noopener">Read more</a>` : null}</div>
  </details>`;
}

// What to show when there is nothing yet: say what it is and what to do next.
export function Empty({ title, children, action }) {
  return html`<div class="empty"><p class="empty-title">${title}</p>${children ? html`<p class="muted">${children}</p>` : null}${action || null}</div>`;
}

// An error that says what went wrong and how to fix it, with an optional retry.
export function ErrorBox({ title, children, retry }) {
  return html`<div class="alert tone-bad" role="alert"><strong>${title}</strong>${children ? html`<p>${children}</p>` : null}
    ${retry ? html`<button type="button" onClick=${retry}>Try again</button>` : null}</div>`;
}

export function Skeleton({ lines = 3 }) {
  return html`<div class="skeleton" role="status" aria-label="Loading">${Array.from({ length: lines }, (_, i) => html`<span key=${i}></span>`)}</div>`;
}
