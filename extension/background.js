import { device } from "./device.js";
import { api, browserStatus, check, LMS } from "./sync.js";

const alarm = "lms-sync";
let changes = 0;
let running;
const active = async () =>
  (await chrome.tabs.query({ url: LMS + "*" })).some((t) => !t.incognito);

chrome.cookies.onChanged.addListener(({ cookie }) => {
  if (
    cookie.name === "MoodleSession" &&
    cookie.domain === new URL(LMS).hostname
  )
    changes++;
});

async function apply(value) {
  const saved = await chrome.cookies.set({
    url: LMS,
    name: "MoodleSession",
    value,
    path: "/",
    secure: true,
    httpOnly: true,
    sameSite: "lax",
  });
  if (!saved) throw new Error("Cookie update failed");
}

function run(connect = false) {
  if (running) return connect ? running.then(() => run(true)) : running;
  running = check(
    { api, device, browserStatus, apply, active, revision: () => changes },
    connect,
  )
    .catch(() => ({ code: "UNAVAILABLE" }))
    .then(async ({ code, until }) => {
      const state = { code, until: until || null, checked: Date.now() };
      return state;
    })
    .finally(() => {
      running = null;
    });
  return running;
}

async function schedule(checkNow = false) {
  if (!(await active())) {
    await chrome.alarms.clear(alarm);
    return;
  }
  if (!(await chrome.alarms.get(alarm))) {
    await chrome.alarms.create(alarm, { periodInMinutes: 1 });
  }
  if (checkNow) await run();
}

chrome.runtime.onInstalled.addListener(async () => {
  await chrome.alarms.clear("sync"); // Previous native-host extension.
  await schedule(true);
});
chrome.runtime.onStartup.addListener(() => schedule(true));
chrome.tabs.onUpdated.addListener((id, info, tab) => {
  if (!tab.incognito && info.status === "complete" && tab.url?.startsWith(LMS))
    schedule(true);
});
chrome.tabs.onRemoved.addListener(() => schedule());
chrome.alarms.onAlarm.addListener((event) => {
  if (event.name === alarm) schedule(true);
});
chrome.runtime.onMessage.addListener((msg, sender, respond) => {
  if (sender.url !== chrome.runtime.getURL("popup.html")) return;
  run(msg === "connect").then(respond);
  return true;
});
