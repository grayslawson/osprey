import { useState } from "preact/hooks";
import { html } from "./html.js";
import { confirmAction } from "./confirm.js";
import { Card, Help } from "./common.js";
import { BackupCard } from "./backup.js";
import { act, refreshState } from "../actions.js";
import { cameraPath, post, put } from "../api.js";
import { cam, session, snapshot } from "../store.js";

const CODECS = ["h264", "h265", "mjpg"];

function FrigateForm({ frigate }) {
  const [url, setUrl] = useState(frigate && frigate.base_url ? frigate.base_url : "");
  const [saving, setSaving] = useState(false);

  async function save(event) {
    event.preventDefault();
    setSaving(true);
    const result = await act(put(cameraPath(cam.value, "/frigate"), { base_url: url.trim() || null }),
      url.trim() ? "Frigate address saved." : "Frigate address cleared.");
    setSaving(false);
    if (result) await refreshState().catch(() => {});
  }

  return html`
    <form class="stack" onSubmit=${save} noValidate>
      <label>Frigate base address
        <input type="url" name="frigate-url" value=${url} placeholder="http://frigate.local:5000"
          onInput=${(event) => setUrl(event.currentTarget.value)} />
      </label>
      <p class="muted">${frigate && frigate.configured ? "Configured." : "Not configured. Frigate autotracking needs this address."}</p>
      <div><button class="primary" type="submit" disabled=${saving}>${saving ? "Saving…" : "Save Frigate address"}</button></div>
    </form>`;
}

function CodecSelect({ track }) {
  async function change(event) {
    const select = event.currentTarget; // currentTarget is cleared after the first await
    const codec = select.value;
    const confirmed = await confirmAction({
      title: "Change codec?", confirmLabel: "Change codec",
      message: `Change ${track.name} to ${codec}? Clients connected to this stream may reconnect.` });
    if (!confirmed) {
      select.value = track.codec;
      return;
    }
    const result = await act(put(cameraPath(cam.value, `/tracks/${encodeURIComponent(track.name)}`), { codec }),
      `${track.name} is now ${codec}.`);
    if (result) await refreshState().catch(() => {});
    else select.value = track.codec;
  }
  return html`
    <label>${track.name} codec
      <select value=${track.codec} onChange=${change}>
        ${CODECS.map((codec) => html`<option value=${codec} key=${codec}>${codec}</option>`)}
      </select>
    </label>`;
}

export function SettingsPage() {
  const state = snapshot.value;
  const value = session.value;
  const camera = state ? state.camera : null;
  const [rebooting, setRebooting] = useState(false);

  async function reboot() {
    if (!camera || camera.connected === false || rebooting) return;
    const confirmed = await confirmAction({
      title: "Reboot camera?",
      message: "The camera will disconnect and reconnect in about a minute. Live video and PTZ control will pause briefly.",
      confirmLabel: "Reboot camera",
      danger: true,
    });
    if (!confirmed) return;
    setRebooting(true);
    try {
      const result = await act(
        post(cameraPath(cam.value, "/reboot")),
        (r) => r.message || "Camera reboot requested.",
      );
      if (result) await refreshState().catch(() => {});
    } finally {
      setRebooting(false);
    }
  }

  return html`
    <div class="grid">
      <${Card} id="camera-title" title="Camera">
        <div class="stack">
          ${camera
            ? html`<dl class="kv">
                <dt>Name</dt><dd>${camera.name}</dd>
                <dt>Model</dt><dd>${camera.model || "unknown"}</dd>
                <dt>Firmware</dt><dd>${camera.firmware || "unknown"}</dd>
                <dt>Adopted</dt><dd>${camera.adopted ? "yes" : "no"}</dd>
              </dl>`
            : html`<p class="muted">No camera is connected yet.</p>`}
          <div class="row">
            <button type="button" class="danger"
              disabled=${!camera || camera.connected === false || rebooting}
              onClick=${reboot}>${rebooting ? "Rebooting…" : "Reboot camera"}</button>
          </div>
        </div>
      </${Card}>

      <${Card} id="frigate-title" title="Frigate" actions=${html`<${Help} term="the Frigate address" doc="frigate-connection.md">Osprey uses this address to read and write Frigate settings for autotracking and Assist. It is the address of the Frigate web interface, not of the camera.</${Help}>`}>
        <${FrigateForm} key=${cam.value} frigate=${state ? state.frigate : null} />
      </${Card}>

      <${Card} id="backup-title" title="Backup and restore">
        <${BackupCard} />
      </${Card}>

      <details class="advanced">
        <summary>Advanced: video tracks and access</summary>
        <div class="grid">
      <${Card} id="tracks-title" title="Video tracks"
        actions=${html`<span class="muted">Changes ask for confirmation</span>`}>
        ${camera && camera.tracks && camera.tracks.length
          ? html`<div class="stack">${camera.tracks.map((track) => html`<${CodecSelect} track=${track} key=${track.name} />`)}</div>`
          : html`<p class="muted">No tracks reported.</p>`}
      </${Card}>

      <${Card} id="access-title" title="Access">
        <p>Sign-in mode: <span class="mono">${value ? value.mode : "unknown"}</span></p>
        <p class="muted">Sign out from the header when you use a shared browser.</p>
      </${Card}>
        </div>
      </details>
    </div>`;
}
