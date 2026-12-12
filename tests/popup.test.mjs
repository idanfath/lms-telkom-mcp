import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

const source = await readFile(
  new URL("../extension/popup.js", import.meta.url),
  "utf8",
);
const html = await readFile(
  new URL("../extension/popup.html", import.meta.url),
  "utf8",
);

async function popup(...replies) {
  const elements = {};
  for (const [, id, attrs] of html.matchAll(/id="([^"]+)"([^>]*)>/g)) {
    elements[id] = {
      dataset: {},
      removeAttribute(name) {
        delete this[name];
      },
      hidden: attrs.includes("hidden"),
    };
  }
  const calls = [];
  const runtime = {
    async sendMessage(mode) {
      calls.push(mode);
      const reply = replies.shift();
      if (!reply) throw new Error("Worker unavailable");
      return { checked: Date.UTC(2026, 11, 15, 1, 30), ...reply };
    },
  };
  const document = { querySelector: (selector) => elements[selector.slice(1)] };
  const opening = runInNewContext(source, { document, chrome: { runtime } });
  assert.ok(elements.login.hidden && elements.connect.hidden);
  assert.ok(elements.check.disabled);
  await opening;
  return { ...elements, calls };
}

test("only offer Cloudflare login on SIGN_IN and pair on explicit request", async () => {
  const ui = await popup(
    { code: "SIGN_IN", origin: "https://sync.example.org" },
    { code: "PAIR_REQUIRED" },
    { code: "VALID" },
  );
  assert.equal(ui.login.href, "https://sync.example.org/");
  assert.ok(!ui.login.hidden && ui.connect.hidden);
  assert.equal(ui.exam.textContent, "Belum diketahui");
  await ui.check.onclick();
  assert.ok(ui.login.hidden && !ui.connect.hidden);
  const pairing = ui.connect.onclick();
  assert.ok(ui.check.disabled && ui.connect.disabled);
  await pairing;
  assert.deepEqual(ui.calls, ["check", "check", "connect"]);
  assert.ok(ui.login.hidden && ui.connect.hidden);
  assert.equal(ui.server.textContent, "Terhubung");
  assert.equal(ui.exam.textContent, "Nonaktif");
  assert.equal(ui.time.textContent, "08.30.00 WIB");
});

test("exam protection shows the server deadline in WIB, even on a different timezone", async () => {
  const ui = await popup(
    { code: "EXAM_MODE_ACTIVE", until: "2026-12-15T03:15:00Z" },
    { code: "EXAM_MODE_ACTIVE", until: "invalid" },
    { code: "EXAM_CONFIG_INVALID" },
  );
  assert.equal(ui.exam.textContent, "Aktif");
  assert.match(ui.detail.textContent, /15 Des 2026.*10\.15 WIB/);
  await ui.check.onclick();
  assert.equal(ui.exam.textContent, "Aktif");
  assert.doesNotMatch(ui.detail.textContent, /Invalid|WIB/);
  await ui.check.onclick();
  assert.equal(ui.exam.textContent, "Jadwal tidak valid");
  assert.ok(ui.login.hidden && ui.connect.hidden);
});

test("LMS expiry and a failed recheck never prompt a Cloudflare login", async () => {
  const ui = await popup({ code: "SESSION_EXPIRED" });
  assert.ok(ui.login.hidden && ui.connect.hidden);
  assert.equal(ui.server.textContent, "Terhubung");
  await ui.check.onclick();
  assert.ok(ui.login.hidden && ui.connect.hidden);
  assert.equal(ui.server.textContent, "Belum diketahui");
  assert.equal(ui.exam.textContent, "Belum diketahui");
  assert.equal(ui.check.disabled, false);
});

test("before setup the popup offers settings without a login destination", async () => {
  const ui = await popup({ code: "UNCONFIGURED" });
  assert.equal(ui.login.href, undefined);
  assert.ok(ui.login.hidden && ui.connect.hidden);
  assert.equal(ui.exam.textContent, "Belum diketahui");
  assert.equal(typeof ui.settings.onclick, "function");
});
