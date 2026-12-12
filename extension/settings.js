export const LMS = "https://lms.telkomuniversity.ac.id/";

export function serverOrigin(input) {
  const url = new URL(input);
  if (
    url.protocol !== "https:" ||
    url.port ||
    url.username ||
    url.password ||
    url.href !== url.origin + "/" ||
    url.href === LMS ||
    url.hostname.endsWith(".") ||
    !/^[a-z0-9.-]+$/.test(url.hostname)
  )
    throw new Error(
      "Gunakan alamat HTTPS server sendiri tanpa path atau port.",
    );
  return url.origin;
}

export function permission(origin) {
  return { origins: [serverOrigin(origin) + "/*"] };
}

export async function settings() {
  const { sync } = await chrome.storage.local.get("sync");
  if (!sync || !(await chrome.permissions.contains(permission(sync.origin))))
    return null;
  return sync;
}

// Disconnect and the final cookie update must never overlap.
export function exclusive(task) {
  return navigator.locks.request("sync-settings", task);
}

export async function requireCurrent(sync) {
  if ((await settings())?.id !== sync.id) throw new Error("Server changed");
}
