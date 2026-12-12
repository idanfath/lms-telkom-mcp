import { openReply } from "./device.js";

export const LMS = "https://lms.telkomuniversity.ac.id/";
export const SYNC = "https://sync.example.org/";

export async function api(path, body = {}) {
  const response = await fetch(SYNC + "v1/" + path, {
    method: "POST",
    credentials: "include",
    redirect: "manual",
    cache: "no-store",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(25000),
  });
  if (
    response.type === "opaqueredirect" ||
    [401, 403].includes(response.status)
  ) {
    return { code: "SIGN_IN" };
  }
  if (!response.ok) throw new Error("Server unavailable");
  return response.json();
}

export async function browserStatus() {
  const options = {
    redirect: "manual",
    credentials: "include",
    cache: "no-store",
    signal: AbortSignal.timeout(15000),
  };
  let response = await fetch(LMS + "my/", options);
  // Manual redirects hide Location. Confirm guest state at the LMS home page
  // instead of following a redirect into an automatic Microsoft login.
  if (response.type === "opaqueredirect") response = await fetch(LMS, options);
  if (!response.url || response.type === "opaqueredirect") return "UNKNOWN";
  const url = new URL(response.url);
  if (url.origin !== new URL(LMS).origin) return "UNKNOWN";
  if (response.status === 401 || url.pathname.startsWith("/login/"))
    return "EXPIRED";
  if (
    !response.ok ||
    !response.headers.get("content-type")?.includes("text/html")
  )
    return "UNKNOWN";
  const html = await response.text();
  if (/<body\b[^>]*(?:\bnotloggedin\b|page-login-index)/i.test(html))
    return "EXPIRED";
  return /"sesskey"\s*:\s*"[^"]+"/.test(html) ? "VALID" : "UNKNOWN";
}

// The only input from the browser session is a local verdict. Never upload its cookie.
export async function check(
  { api, device, browserStatus, apply, active, revision },
  connect = false,
) {
  let status = await api("status");
  if (connect && ["READY", "PAIR_REQUIRED"].includes(status.code)) {
    const { public_key } = await device(true);
    status = await api("pair", { public_key });
  }
  if (status.code !== "READY") return status;
  if (!(await active())) return { code: "IDLE" };
  const state = await browserStatus();
  if (state !== "EXPIRED") return { code: state };
  const identity = await device();
  if (!identity) return { code: "PAIR_REQUIRED" };
  const nonce = crypto.randomUUID().replaceAll("-", "");
  const result = await api("sync", { public_key: identity.public_key, nonce });
  if (result.code !== "READY") return result;
  const reply = await openReply(identity.key, result.sealed, nonce);
  // A login or exam may have started while the network request was in flight.
  const current = await browserStatus();
  if (current !== "EXPIRED") return { code: current };
  const before = revision();
  status = await api("status");
  if (status.code !== "READY") return status;
  if (
    !(await active()) ||
    before !== revision() ||
    reply.expires * 1000 <= Date.now()
  ) {
    return { code: "DEFERRED" };
  }
  await apply(reply.session);
  return {
    code: (await browserStatus()) === "VALID" ? "RESTORED" : "UNVERIFIED",
  };
}
