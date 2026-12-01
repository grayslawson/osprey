import { useEffect, useState } from "preact/hooks";
import { html } from "./html.js";
import { Empty } from "./common.js";
import { loadLogs } from "../actions.js";
import { logEntries } from "../store.js";

const LEVELS = { INFO: 20, WARNING: 30, ERROR: 40, CRITICAL: 50 };

function toneOf(level) {
  if (level === "ERROR" || level === "CRITICAL") return "bad";
  if (level === "WARNING") return "warn";
  return "muted";
}

// Lines that differ only in their numbers (a clock step, a retry count) are one repeat.
export function repeatKey(entry) {
  return `${entry.level}\u0000${entry.logger}\u0000${entry.message.replace(/\d+/g, "#")}`;
}

// Consecutive entries with the same key form one group. Input and output are newest first.
export function groupRepeats(entries) {
  const groups = [];
  for (const entry of entries) {
    const key = repeatKey(entry);
    const last = groups[groups.length - 1];
    if (last && last.key === key) last.entries.push(entry);
    else groups.push({ key, entries: [entry] });
  }
  return groups;
}

function text(entry) {
  return html`<strong>${entry.level}</strong> <span class="muted">${entry.logger}</span> ${entry.message}`;
}

function line(entry) {
  return html`<span class="muted">${entry.timestamp}</span> ${text(entry)}`;
}

function download(lines) {
  const blob = new Blob([lines.join("\n") + "\n"], { type: "text/plain" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = "osprey-log.txt";
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function LogsPage() {
  const [level, setLevel] = useState("INFO");
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState("");
  const [open, setOpen] = useState({}); // expanded groups, by the seq of their oldest record

  useEffect(() => {
    loadLogs();
  }, []);

  const needle = query.trim().toLowerCase();
  const visible = logEntries.value.filter((entry) =>
    (LEVELS[entry.level] || 0) >= LEVELS[level] &&
    (!needle || `${entry.logger} ${entry.message}`.toLowerCase().includes(needle)));
  const lines = visible.map((e) => `${e.timestamp} ${e.level} ${e.logger}: ${e.message}`);

  async function copy() {
    try {
      await navigator.clipboard.writeText(lines.join("\n"));
      setStatus(`Copied ${lines.length} records.`);
    } catch (error) {
      setStatus("Copy is not available here. Use Download instead.");
    }
  }

  return html`
    <section aria-labelledby="logs-title">
      <h2 id="logs-title">Logs</h2>
      <div class="log-toolbar">
        <label>Minimum level
          <select value=${level} onChange=${(event) => setLevel(event.currentTarget.value)}>
            ${["INFO", "WARNING", "ERROR"].map((name) => html`<option value=${name} key=${name}>${name}</option>`)}
          </select>
        </label>
        <label>Search
          <input type="search" value=${query} onInput=${(event) => setQuery(event.currentTarget.value)} />
        </label>
        <button type="button" onClick=${() => loadLogs()}>Refresh</button>
        <button type="button" onClick=${copy}>Copy</button>
        <button type="button" onClick=${() => download(lines)}>Download</button>
      </div>
      <p class="muted" role="status">${visible.length} record(s) shown. ${status}</p>
      ${visible.length === 0 ? html`<${Empty} title="No log records match">${logEntries.value.length ? "Lower the minimum level or clear the search." : "Osprey has not logged anything yet."}</${Empty}>` : null}
      <ol class="log-list" hidden=${visible.length === 0} tabindex="0" aria-label="Log records, newest first">
        ${groupRepeats(visible).map((group) => {
          const [newest] = group.entries;
          // Keyed by the oldest record, so a live record added to the top group leaves its row in place.
          const oldest = group.entries[group.entries.length - 1];
          const tone = `tone-${toneOf(newest.level)}`;
          if (group.entries.length === 1) return html`<li class=${tone} key=${oldest.seq}>${line(newest)}</li>`;
          const isOpen = !!open[oldest.seq];
          const id = `log-group-${oldest.seq}`;
          const toggle = () => setOpen((o) => ({ ...o, [oldest.seq]: !o[oldest.seq] }));
          return html`<li class=${`${tone} log-group`} key=${oldest.seq}>
            <div class="log-group-head">
              <button type="button" class="log-toggle" aria-expanded=${isOpen ? "true" : "false"}
                aria-controls=${isOpen ? id : undefined} onClick=${toggle}>
                ${isOpen ? "Hide" : "Show"} ${group.entries.length} lines</button>
              <span class="log-count">×${group.entries.length}</span>
              <span class="muted">${oldest.timestamp} to ${newest.timestamp}</span>
              <div>${text(newest)}</div>
            </div>
            ${isOpen ? html`<ol class="log-members" id=${id} aria-label="Repeated records">
              ${group.entries.map((entry) => html`<li class="tone-${toneOf(entry.level)}" key=${entry.seq}>${line(entry)}</li>`)}
            </ol>` : null}
          </li>`;
        })}
      </ol>
    </section>`;
}
