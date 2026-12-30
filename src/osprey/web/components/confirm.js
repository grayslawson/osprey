import { useEffect, useRef } from "preact/hooks";
import { signal } from "@preact/signals";
import { html } from "./html.js";

const pending = signal(null); // { title, message, confirmLabel, danger, resolve }

// Themed replacement for window.confirm: `if (!(await confirmAction({...}))) return;`.
// Cancel is the default (focused); Escape, Cancel and the backdrop all resolve false.
export function confirmAction({ title, message, confirmLabel = "Confirm", danger = false }) {
  return new Promise((resolve) => {
    if (pending.value) pending.value.resolve(false);
    pending.value = { title, message, confirmLabel, danger, resolve, opener: document.activeElement };
  });
}

// One host, mounted once in the shell. A native modal <dialog> gives the focus trap, inert page,
// Escape handling and focus return to the opener; the role makes screen readers announce it at once.
export function ConfirmHost() {
  const ref = useRef(null);
  const ask = pending.value;
  useEffect(() => () => {
    if (pending.value) {
      pending.value.resolve(false);
      pending.value = null;
    }
  }, []);
  useEffect(() => {
    const el = ref.current;
    if (!el || !ask) return;
    if (!el.open) el.showModal();
    el.querySelector("[data-cancel]").focus();
  }, [ask]);
  if (!ask) return null;
  const done = (answer) => {
    if (ref.current) ref.current.close(); // leave the modal state first, or the opener cannot take focus
    pending.value = null;
    ask.resolve(answer);
    if (ask.opener && ask.opener.isConnected) ask.opener.focus(); // the panel unmounts, so return focus by hand
  };
  return html`
    <dialog ref=${ref} class="confirm" role="alertdialog" aria-modal="true"
      aria-labelledby="confirm-title" aria-describedby="confirm-message"
      onCancel=${(event) => { event.preventDefault(); done(false); }}
      onKeyDown=${(event) => { // wrap Tab inside the panel instead of leaving to the browser chrome
        if (event.key !== "Tab") return;
        const [first, last] = ref.current.querySelectorAll("button");
        const edge = event.shiftKey ? first : last;
        if (document.activeElement === edge) { event.preventDefault(); (event.shiftKey ? last : first).focus(); }
      }}
      onClick=${(event) => { if (event.target === ref.current) done(false); }}>
      <h2 id="confirm-title">${ask.title}</h2>
      <p id="confirm-message">${ask.message}</p>
      <div class="row confirm-actions">
        <button type="button" data-cancel onClick=${() => done(false)}>Cancel</button>
        <button type="button" class=${ask.danger ? "danger" : "primary"} onClick=${() => done(true)}>${ask.confirmLabel}</button>
      </div>
    </dialog>`;
}
