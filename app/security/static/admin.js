"use strict";

const errors = {
  authentication_required: "Přihlášení vypršelo. Přihlaste se znovu.",
  csrf_invalid: "Platnost formuláře vypršela. Obnovte stránku.",
  not_found: "Záznam nebyl nalezen.",
  validation_error: "Zkontrolujte formát a rozsah zadaných údajů.",
  active_deployment_exists: "Stanice už má aktivní nasazení.",
  incompatible: "Vydání není kompatibilní s touto stanicí.",
  release_unavailable: "Vydání není dostupné.",
  already_running: "Stanice již tuto binárku používá.",
  deployment_completed: "Dokončené nasazení nelze zrušit.",
  deployment_inactive: "Nasazení už není aktivní.",
  attempt_active: "Vyčkejte na dokončení otevřeného pokusu.",
  retry_not_required: "Pokus není blokovaný.",
  reason_required: "Vyplňte důvod.",
  release_exists: "Tento produkt a build už v katalogu jsou.",
  firmware_too_large: "Obraz přesahuje povolenou velikost.",
  metadata_too_large: "Metadata jsou příliš dlouhá.",
  upload_busy: "Jiné nahrávání ještě probíhá. Zkuste to později.",
  invalid_metadata: "Zkontrolujte formát metadat vydání.",
  firmware_metadata_mismatch: "Čip nebo verze neodpovídají údajům z obrazu.",
  invalid_firmware: "Neplatný obraz. Ověřte typ čipu a verzi uvnitř souboru.",
  request_too_large: "Požadavek přesahuje povolenou velikost.",
  rate_limited: "Server je vytížený. Zkuste to později.",
  unavailable: "Úložiště je dočasně nedostupné."
};

async function api(path, {method = "GET", body, signal} = {}) {
  const headers = {Accept: "application/json"};
  if (method !== "GET") {
    headers["X-CSRF-Token"] = document.querySelector('input[name="csrf_token"]').value;
    if (body !== undefined && !(body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    }
  }
  const response = await fetch("/api/v1/admin" + path, {
    method, headers, body, signal, mode: "same-origin", redirect: "error", cache: "no-store"
  });
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const code = data?.error?.code;
    const message = Object.hasOwn(errors, code) ? errors[code] : "Požadavek se nezdařil (HTTP " + response.status + ").";
    throw Object.assign(new Error(message), {code, status: response.status});
  }
  return data;
}

function notify(message, isError = false) {
  const node = document.getElementById("notice");
  node.textContent = message;
  node.hidden = !message;
  node.className = isError ? "bad" : "good";
}

async function run(control, action) {
  if (control.dataset.busy) return;
  control.dataset.busy = "1";
  const buttons = control.matches("button") ? [control] :
    [...control.querySelectorAll('button:not(:disabled), input[type="submit"]:not(:disabled)')];
  buttons.forEach(button => button.disabled = true);
  notify("");
  try {
    return await action();
  } catch (error) {
    notify(error instanceof TypeError ? "Ověřte spojení se serverem a stav záznamu." : error.message, true);
  } finally {
    buttons.forEach(button => button.disabled = false);
    delete control.dataset.busy;
  }
}

function esc(value) {
  const symbols = {"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"};
  return String(value ?? "").replace(/[&<>"']/g, c => symbols[c]);
}
const dateFormat = new Intl.DateTimeFormat("cs-CZ", {
  timeZone: document.documentElement.dataset.zone, dateStyle: "medium", timeStyle: "medium"
});
function localTime(iso) { return iso ? dateFormat.format(new Date(iso)) : "—"; }
function bytes(size) { return size == null ? "—" : size.toLocaleString("cs-CZ") + " B"; }
window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });
