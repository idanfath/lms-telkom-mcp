import { exclusive, requireCurrent, settings } from "./settings.js";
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

async function inspect(sync, connect) {
  const result = await check(
    {
      api: async (path, body) => {
        await requireCurrent(sync);
        return api(sync.origin, path, body);
      },
      device: (create) => device(sync.key, create),
      browserStatus,
      apply: (value) =>
        exclusive(async () => {
          await requireCurrent(sync);
          await apply(value);
        }),
      active,
      revision: () => changes,
    },
    connect,
  );
  await requireCurrent(sync);
  return { ...result, origin: sync.origin, minutes: sync.minutes };
}

async function run(connect = false) {
  try {
    const sync = await settings();
    if (!sync) return { code: "UNCONFIGURED" };
    if (running) {
      if (!connect && running.id === sync.id) return await running.promise;
      await running.promise.catch(() => {});
      await requireCurrent(sync);
      return run(connect);
    }
    const promise = inspect(sync, connect).finally(() => {
      running = null;
    });
    running = { id: sync.id, promise };
    return await promise;
  } catch {
    return { code: "UNAVAILABLE" };
  }
}

async function schedule(checkNow = false) {
  const sync = await settings();
  if (!sync || !(await active())) {
    await chrome.alarms.clear(alarm);
    return;
  }
  if ((await chrome.alarms.get(alarm))?.periodInMinutes !== sync.minutes) {
    await chrome.alarms.create(alarm, { periodInMinutes: sync.minutes });
  }
  if (checkNow) await run();
}

chrome.storage.onChanged.addListener((updates, area) => {
  if (area === "local" && updates.sync) schedule(true);
});
chrome.permissions.onRemoved.addListener(() => schedule());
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
  run(msg === "connect").then(({ code, until, origin, minutes }) =>
    respond({ code, until, origin, minutes, checked: Date.now() }),
  );
  return true;
});
