import { useState } from "preact/hooks";
import { html } from "./html.js";
import { act } from "../actions.js";
import { toast } from "../store.js";
import { get, post } from "../api.js";

// Download one file with every camera's presets (focus included), the patrol, and Assist's settings.
async function download() {
  const document = await get("api/v1/backup");
  const link = window.document.createElement("a");
  const url = URL.createObjectURL(new Blob([JSON.stringify(document, null, 1)], { type: "application/json" }));
  link.href = url;
  link.download = `osprey-backup-${new Date().toISOString().slice(0, 10)}.json`;
  window.document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return document;
}

export function BackupCard() {
  const [bundle, setBundle] = useState(null);
  const [plan, setPlan] = useState(null);
  const [busy, setBusy] = useState(false);

  async function choose(event) {
    const input = event.currentTarget;
    const file = input.files && input.files[0];
    input.value = "";
    setPlan(null);
    setBundle(null);
    if (!file) return;
    let parsed;
    try {
      parsed = JSON.parse(await file.text());
    } catch (cause) {
      toast("That file is not an Osprey backup (it is not JSON).", "bad");
      return;
    }
    const checked = await act(post("api/v1/backup/restore", { bundle: parsed, dry_run: true }));
    if (checked) {
      setBundle(parsed);
      setPlan(checked);
    }
  }

  async function restore() {
    setBusy(true);
    const done = await act(post("api/v1/backup/restore", { bundle }),
      (r) => `Restored. The earlier state is kept as ${r.snapshot}.`);
    setBusy(false);
    if (done) {
      setBundle(null);
      setPlan(null);
    }
  }

  const cameras = plan ? Object.entries(plan.cameras || {}) : [];
  const skipped = plan && Array.isArray(plan.skipped) ? plan.skipped : [];
  return html`
    <div class="stack">
      <p class="muted">One file holds your presets with their focus, the patrol, and Assist's settings and learning.
        It holds no passwords, tokens or pictures.</p>
      <div><button type="button" onClick=${() => act(download(), "Backup downloaded.")}>Download backup</button></div>
      <label>Restore from a backup file
        <input type="file" accept="application/json,.json" onChange=${choose} />
      </label>
      ${plan && html`
        <div class="stack" role="status">
          <p>This will write:</p>
          <ul>
            ${cameras.map(([id, c]) => html`<li key=${id}>${id}: ${c.presets} preset${c.presets === 1 ? "" : "s"}${c.sentry ? " and the patrol" : ""}</li>`)}
            ${plan.assist && html`<li>Assist settings and learning</li>`}
          </ul>
          ${skipped.length > 0 && html`<p class="muted">Not in this install, skipped: ${skipped.join(", ")}.</p>`}
          <p class="muted">Presets in the file replace presets in the same slots; other presets stay. If anything fails, every change is undone.</p>
          <div><button class="primary" type="button" disabled=${busy} onClick=${restore}>${busy ? "Restoring…" : "Restore"}</button></div>
        </div>`}
    </div>`;
}
