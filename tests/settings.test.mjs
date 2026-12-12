import assert from "node:assert/strict";
import { test } from "node:test";
import {
  permission,
  requireCurrent,
  serverOrigin,
  settings,
} from "../extension/settings.js";

test("only a dedicated HTTPS origin receives permission", () => {
  assert.equal(
    serverOrigin("https://SYNC.example.org/"),
    "https://sync.example.org",
  );
  assert.deepEqual(permission("https://sync.example.org"), {
    origins: ["https://sync.example.org/*"],
  });
  for (const url of [
    "http://example.org",
    "https://user@example.org",
    "https://example.org:8888",
    "https://example.org/path",
    "https://example.org?key=value",
    "https://*.example.org",
    "https://lms.telkomuniversity.ac.id",
    "file:///tmp/test",
  ])
    assert.throws(() => permission(url));
});

test("disconnection, permission loss and server replacement invalidate ongoing work", async (t) => {
  let sync = { id: "old", origin: "https://sync.example.org" };
  const previous = sync;
  let granted = true;
  globalThis.chrome = {
    storage: { local: { get: async () => ({ sync }) } },
    permissions: { contains: async () => granted },
  };
  t.after(() => delete globalThis.chrome);
  await requireCurrent(previous);
  granted = false;
  assert.equal(await settings(), null);
  await assert.rejects(requireCurrent(previous));
  granted = true;
  sync = null;
  await assert.rejects(requireCurrent(previous));
  sync = { id: "new", origin: "https://other.example.org" };
  await assert.rejects(requireCurrent(previous));
});

test("switch servers and reconnect without sharing the original pairing", async (t) => {
  const elements = {};
  const prefs = {};
  const grants = new Set();
  let denied = false;
  globalThis.document = {
    querySelector: (selector) => (elements[selector] ??= {}),
  };
  globalThis.chrome = {
    storage: {
      local: {
        get: async () => ({ ...prefs }),
        set: async (values) => Object.assign(prefs, values),
        remove: async (key) => delete prefs[key],
      },
    },
    permissions: {
      request: async ({ origins }) => {
        if (denied) return false;
        grants.add(origins[0]);
        return true;
      },
      remove: async ({ origins }) => grants.delete(origins[0]),
    },
  };
  t.after(() => {
    delete globalThis.chrome;
    delete globalThis.document;
  });
  await import("../extension/options.js");
  async function save(origin) {
    elements["#url"].value = origin;
    elements["#interval"].valueAsNumber = 3;
    await elements.form.onsubmit({ preventDefault() {} });
    assert.equal(prefs.sync.origin, origin);
    assert.equal(prefs.sync.minutes, 3);
    assert.deepEqual([...grants], [origin + "/*"]);
  }
  await save("https://a.example.org");
  assert.equal(prefs.sync.key, "pair");
  await elements["#disconnect"].onclick();
  assert.equal(prefs.sync, undefined);
  assert.equal(grants.size, 0);
  await save("https://b.example.org");
  assert.notEqual(prefs.sync.key, "pair");
  await elements["#disconnect"].onclick();
  await save("https://a.example.org");
  assert.equal(prefs.sync.key, "pair");

  await elements["#disconnect"].onclick();
  denied = true;
  elements["#url"].value = "https://c.example.org";
  elements["#interval"].value = "7";
  await elements.form.onsubmit({ preventDefault() {} });
  assert.equal(prefs.sync, undefined);
  assert.equal(elements["#url"].value, "https://c.example.org");
  assert.equal(elements["#interval"].value, "7");
});
