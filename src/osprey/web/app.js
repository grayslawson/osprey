// Osprey operator app: a no-build ES-module shell (Preact + htm + signals,
// vendored under ui/vendor). Served as static files by src/osprey/webapi.py.
import "@preact/signals";
import { render } from "preact";
import { html } from "./components/html.js";
import { Loading, Toasts } from "./components/common.js";
import { Locked, Login } from "./components/session.js";
import { OverviewPage } from "./components/overview.js";
import { LivePage } from "./components/live.js";
import { HealthPage } from "./components/health.js";
import { LogsPage } from "./components/logs.js";
import { SentryPage } from "./components/sentry.js";
import { AssistTab } from "./components/assist.js";
import { InsightsTab } from "./components/insights.js";
import { SurveyTab } from "./components/survey.js";
import { CamerasPage } from "./components/cameras.js";
import { LeasePill } from "./components/lease.js";
import { SettingsPage } from "./components/settings.js";
import { boot, selectCamera, signOut } from "./actions.js";
import {
  applyStoredTheme, bootError, cam, cameras, connection, cycleTheme, pending, route, session, snapshot, theme,
} from "./store.js";

const VIEWS = [
  ["overview", "Overview"],
  ["live", "Live"],
  ["cameras", "Cameras"],
  ["health", "Health"],
  ["logs", "Logs"],
  ["settings", "Settings"],
  ["patrol", "Patrol"],
  ["assist", "Assist"],
  ["insights", "Insights"],
  ["survey", "Survey"],
];

const THEME_TEXT = { auto: "Auto", light: "Light", dark: "Dark" };

function ThemeButton() {
  const label = theme.value;
  return html`<button type="button" class="quiet" onClick=${cycleTheme}
    title="Colour theme: Auto follows your device. Press to change."
    aria-label=${`Colour theme: ${THEME_TEXT[label]}. Press to change.`}>
    <span aria-hidden="true">${label === "dark" ? "\u263E" : label === "light" ? "\u2600" : "\u25D0"}</span> ${THEME_TEXT[label]}</button>`;
}

function Logo() {
  return html`<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
    <path d="M3 12c3-5 6-7 9-7s6 2 9 7c-3 5-6 7-9 7s-6-2-9-7z" /><circle cx="12" cy="12" r="3" /></svg>`;
}

function CameraSwitch() {
  const list = cameras.value;
  if (list.length < 2) return null;
  return html`
    <label class="inline">Camera
      <select value=${cam.value} onChange=${(event) => {
        const id = event.currentTarget.value;
        window.location.hash = `#/${route.value.view}?cam=${encodeURIComponent(id)}`;
        selectCamera(id);
      }}>
        ${list.map((c) => html`<option value=${c.id} key=${c.id}>${c.name}</option>`)}
      </select>
    </label>`;
}

function ConnectionPill() {
  const labels = {
    live: ["Live", "ok"],
    polling: ["Polling every 5 s", "warn"],
    connecting: ["Connecting", "muted"],
    offline: ["Offline", "bad"],
  };
  const [text, tone] = labels[connection.value] || labels.connecting;
  return html`<span class="pill tone-${tone}" role="status">
    <span class="dot" aria-hidden="true"></span>${text}</span>`;
}

function Header() {
  const value = session.value;
  const canSignOut = !!value && value.mode === "password" && value.authenticated;
  return html`
    <header class="app-header">
      <div class="brand"><${Logo} />Osprey <small>operator console</small></div>
      <${CameraSwitch} />
      <${LeasePill} />
      <${ConnectionPill} />
      <${ThemeButton} />
      ${canSignOut ? html`<button type="button" onClick=${signOut}>Sign out</button>` : null}
    </header>`;
}

function Nav() {
  const active = route.value.view;
  const assistOn = !!(snapshot.value && snapshot.value.assist && snapshot.value.assist.enabled);
  const shown = (key) => (key === "cameras" ? cameras.value.length > 1
    : ["assist", "insights", "survey"].includes(key) ? assistOn : true);
  const suffix = cam.value ? `?cam=${encodeURIComponent(cam.value)}` : "";
  const checks = snapshot.value && snapshot.value.health ? snapshot.value.health.checks || [] : [];
  const problems = checks.filter((c) => c.status === "bad").length;
  const flagged = checks.filter((c) => c.status !== "ok").length;
  const counts = { health: [flagged, problems ? "problems" : "warnings", problems > 0], assist: [pending.value, "waiting for you", false] };
  return html`
    <nav class="tabs" aria-label="Sections">
      ${VIEWS.filter(([key]) => shown(key)).map(([key, label]) => html`
        <a href=${`#/${key}${suffix}`} key=${key} aria-current=${active === key ? "page" : null} class=${counts[key] && counts[key][2] ? "has-bad" : ""}>${label}${counts[key] && counts[key][0] > 0
          ? html`<span class="count" aria-label=${`, ${counts[key][0]} ${counts[key][1]}`}>${counts[key][0]}</span>` : null}</a>`)}
    </nav>`;
}

function View() {
  switch (route.value.view) {
    case "cameras":
      return html`<${CamerasPage} />`;
    case "health":
      return html`<${HealthPage} />`;
    case "logs":
      return html`<${LogsPage} />`;
    case "patrol":
      return html`<${SentryPage} />`;
    case "assist":
      return html`<${AssistTab} />`;
    case "insights":
      return html`<${InsightsTab} />`;
    case "survey":
      return html`<${SurveyTab} />`;
    case "settings":
      return html`<${SettingsPage} />`;
    case "live":
      return html`<${LivePage} />`;
    default:
      return html`<${OverviewPage} />`;
  }
}

function Shell() {
  return html`
    <${Header} />
    <${Nav} />
    <main id="main" class="app-main" tabindex="-1">
      <h1 class="sr-only">${(VIEWS.find(([key]) => key === route.value.view) || VIEWS[0])[1]}</h1>
      ${bootError.value ? html`<p class="alert tone-bad" role="alert">${bootError.value}</p>` : null}
      <${View} />
    </main>
    <${Toasts} />`;
}

function App() {
  const value = session.value;
  if (!value) {
    if (bootError.value) {
      return html`<main id="main" class="centered" tabindex="-1">
        <h1>Osprey cannot be reached</h1>
        <p class="alert tone-bad" role="alert">${bootError.value}</p>
        <button type="button" class="primary" onClick=${() => window.location.reload()}>Try again</button>
      </main>`;
    }
    return html`<${Loading} />`;
  }
  if (value.mode === "locked") return html`<${Locked} />`;
  if (value.mode === "password" && !value.authenticated) return html`<${Login} />`;
  return html`<${Shell} />`;
}

applyStoredTheme();
render(html`<${App} />`, document.getElementById("app"));
boot();
