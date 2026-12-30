// Osprey operator app: a no-build ES-module shell (Preact + htm + signals,
// vendored under ui/vendor). Served as static files by src/osprey/webapi.py.
import "@preact/signals";
import { render } from "preact";
import { useEffect, useRef, useState } from "preact/hooks";
import { html } from "./components/html.js";
import { Loading, Toasts } from "./components/common.js";
import { ConfirmHost } from "./components/confirm.js";
import { Locked, Login } from "./components/session.js";
import { Icon } from "./components/icons.js";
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
    <${Icon} name=${label === "dark" ? "moon" : label === "light" ? "sun" : "monitor"} /> ${THEME_TEXT[label]}</button>`;
}

function Logo() {
  return html`<${Icon} name="eye" size=${26} />`;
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
  const row = useRef(null);
  const [edges, setEdges] = useState({ start: false, end: false });
  const assistOn = !!(snapshot.value && snapshot.value.assist && snapshot.value.assist.enabled);
  const shown = (key) => (key === "cameras" ? cameras.value.length > 1
    : ["assist", "insights", "survey"].includes(key) ? assistOn : true);
  const suffix = cam.value ? `?cam=${encodeURIComponent(cam.value)}` : "";
  const checks = snapshot.value && snapshot.value.health ? snapshot.value.health.checks || [] : [];
  const problems = checks.filter((c) => c.status === "bad").length;
  const flagged = checks.filter((c) => c.status !== "ok").length;
  const counts = { health: [flagged, problems ? "problems" : "warnings", problems > 0], assist: [pending.value, "waiting for you", false] };
  const items = VIEWS.filter(([key]) => shown(key));

  // Re-sync when the tab set or badge counts change. Sets state only when an edge flips.
  useEffect(() => {
    const bar = row.current;
    const sync = () => {
      const start = bar.scrollLeft > 1;
      const end = bar.scrollLeft + bar.clientWidth < bar.scrollWidth - 1;
      setEdges((prev) => (prev.start === start && prev.end === end ? prev : { start, end }));
    };
    sync();
    bar.addEventListener("scroll", sync, { passive: true });
    const observer = new ResizeObserver(sync);
    observer.observe(bar);
    return () => {
      bar.removeEventListener("scroll", sync);
      observer.disconnect();
    };
  }, [items.length, flagged, pending.value]);

  // Bring the active tab into view on load and on change, clear of the edge fades (2.5rem).
  useEffect(() => {
    const bar = row.current;
    const current = bar.querySelector('[aria-current="page"]');
    if (!current) return;
    const edge = 40;
    const box = bar.getBoundingClientRect();
    const tab = current.getBoundingClientRect();
    if (tab.left < box.left + edge) bar.scrollLeft -= box.left + edge - tab.left;
    else if (tab.right > box.right - edge) bar.scrollLeft += tab.right - (box.right - edge);
  }, [active, items.length]);

  const fades = `${edges.start ? " fade-start" : ""}${edges.end ? " fade-end" : ""}`;
  return html`
    <nav class=${`tabs${fades}`} aria-label="Sections">
      <div class="tabs-row" ref=${row}>
        ${items.map(([key, label]) => html`
          <a href=${`#/${key}${suffix}`} key=${key} aria-current=${active === key ? "page" : null} class=${counts[key] && counts[key][2] ? "has-bad" : ""}>${label}${counts[key] && counts[key][0] > 0
            ? html`<span class="count" aria-label=${`, ${counts[key][0]} ${counts[key][1]}`}>${counts[key][0]}</span>` : null}</a>`)}
      </div>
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
    <${ConfirmHost} />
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
