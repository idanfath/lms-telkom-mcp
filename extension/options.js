import { exclusive, permission, serverOrigin } from "./settings.js";

const form = document.querySelector("form");
const url = document.querySelector("#url");
const interval = document.querySelector("#interval");
const save = document.querySelector("#save");
const disconnect = document.querySelector("#disconnect");
const connection = document.querySelector("#connection");
const hint = document.querySelector("#url-hint");
const status = document.querySelector("[role=status]");
let current;

async function load() {
  current = (await chrome.storage.local.get("sync")).sync;
  url.value = current?.origin || "";
  url.readOnly = Boolean(current);
  interval.value = current?.minutes || 1;
  connection.hidden = !current;
  hint.textContent = current
    ? "Putuskan koneksi dulu untuk mengganti server."
    : "Alamat HTTPS tanpa path atau port.";
  save.textContent = current ? "Simpan pengaturan" : "Simpan server";
  form.hidden = false;
}

async function update(operation) {
  save.disabled = disconnect.disabled = true;
  status.textContent = status.className = "";
  const typed = [url.value, interval.value];
  let failed = false;
  try {
    await operation();
  } catch (error) {
    status.textContent = error.message;
    status.className = "error";
    failed = true;
  } finally {
    await load();
    // Keep unsaved input so a denied permission can be retried.
    if (failed) {
      if (!current) url.value = typed[0];
      interval.value = typed[1];
    }
    save.disabled = disconnect.disabled = false;
  }
}

form.onsubmit = (event) => {
  event.preventDefault();
  return update(async () => {
    const origin = serverOrigin(url.value);
    const minutes = interval.valueAsNumber;
    if (!(await chrome.permissions.request(permission(origin))))
      throw new Error("Izin server diperlukan.");
    await exclusive(async () => {
      const { sync, firstOrigin } = await chrome.storage.local.get([
        "sync",
        "firstOrigin",
      ]);
      if (sync?.id !== current?.id)
        throw new Error("Pengaturan berubah. Coba lagi.");
      // Keep the existing v2.0 pairing for the first server after upgrade.
      const first = firstOrigin || origin;
      await chrome.storage.local.set({
        firstOrigin: first,
        sync: {
          origin,
          minutes,
          id: crypto.randomUUID(),
          key: origin === first ? "pair" : origin,
        },
      });
    });
    status.textContent =
      "Tersimpan. Buka popup LMS Telkom untuk mengecek koneksi.";
  });
};

disconnect.onclick = () =>
  update(() =>
    exclusive(async () => {
      const { sync } = await chrome.storage.local.get("sync");
      if (!sync || sync.id !== current.id)
        throw new Error("Pengaturan berubah. Coba lagi.");
      await chrome.storage.local.remove("sync");
      await chrome.permissions.remove(permission(sync.origin));
      status.textContent =
        "Sinkronisasi berhenti. Masukkan alamat baru untuk beralih server.";
    }),
  );
await load();
