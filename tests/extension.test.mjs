import { test } from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createHash } from "node:crypto";
import { check, browserStatus } from "../extension/sync.js";

const keys = await crypto.subtle.generateKey(
  {
    name: "RSA-OAEP",
    modulusLength: 3072,
    publicExponent: new Uint8Array([1, 0, 1]),
    hash: "SHA-256",
  },
  false,
  ["encrypt", "decrypt"],
);

function mock({
  states = [],
  statuses = [],
  expires = 30,
  mismatch = false,
} = {}) {
  const writes = [],
    calls = [];
  return {
    writes,
    calls,
    active: async () => true,
    revision: () => 0,
    device: async () => ({
      key: keys.privateKey,
      public_key: "test-public-key",
    }),
    browserStatus: async () => states.shift() || "EXPIRED",
    apply: async (session) => writes.push(session),
    async api(path, body) {
      calls.push(path);
      if (path === "status") return { code: statuses.shift() || "READY" };
      if (path !== "sync") return { code: "READY" };
      assert.deepEqual(Object.keys(body).sort(), ["nonce", "public_key"]);
      const payload = JSON.stringify({
        session: "mock-session",
        nonce: mismatch ? "wrong" : body.nonce,
        expires: Math.floor(Date.now() / 1000) + expires,
      });
      const encrypted = await crypto.subtle.encrypt(
        { name: "RSA-OAEP" },
        keys.publicKey,
        new TextEncoder().encode(payload),
      );
      return {
        code: "READY",
        sealed: Buffer.from(encrypted).toString("base64"),
      };
    },
  };
}

test("restores one expired browser session then verifies locally", async () => {
  const input = mock({ states: ["EXPIRED", "EXPIRED", "VALID"] });
  assert.deepEqual(await check(input), { code: "RESTORED" });
  assert.deepEqual(input.calls, ["status", "sync", "status"]);
  assert.deepEqual(input.writes, ["mock-session"]);
});
for (const code of [
  "EXAM_MODE_ACTIVE",
  "EXAM_CONFIG_INVALID",
  "SIGN_IN",
  "PAIR_REQUIRED",
]) {
  test("no sync or LMS probe for " + code, async () => {
    const input = mock({ statuses: [code] });
    input.browserStatus = () => assert.fail("Unexpected browser probe");
    assert.deepEqual(await check(input), { code });
    assert.deepEqual(input.calls, ["status"]);
  });
}
for (const state of ["VALID", "UNKNOWN"]) {
  test("preserve browser when " + state, async () => {
    const input = mock({ states: [state] });
    assert.equal((await check(input)).code, state);
    assert.deepEqual(input.calls, ["status"]);
    assert.equal(input.writes.length, 0);
  });
}
test("fresh login or exam while waiting prevents overwrite", async () => {
  for (const input of [
    mock({ states: ["EXPIRED", "VALID"] }),
    mock({ statuses: ["READY", "EXAM_MODE_ACTIVE"] }),
  ]) {
    await check(input);
    assert.equal(input.writes.length, 0);
  }
});
test("reject expired and stale replies", async () => {
  for (const input of [mock({ expires: -2 }), mock({ mismatch: true })]) {
    await assert.rejects(check(input), /Invalid sync reply/);
    assert.equal(input.writes.length, 0);
  }
});
test("only pair on explicit connect", async () => {
  const input = mock({ statuses: ["PAIR_REQUIRED"], states: ["VALID"] });
  await check(input, true);
  assert.deepEqual(input.calls, ["status", "pair"]);
});
test("no LMS work without a tab", async () => {
  const input = mock();
  input.active = async () => false;
  assert.equal((await check(input)).code, "IDLE");
  assert.deepEqual(input.calls, ["status"]);
});
test("browser treats a network failure as inconclusive", async (t) => {
  t.mock.method(globalThis, "fetch", async () => ({
    url: "https://lms.telkomuniversity.ac.id/my/",
    status: 503,
    ok: false,
  }));
  assert.equal(await browserStatus(), "UNKNOWN");
});
test("manifest matches the fixed extension origin and has no native host", async () => {
  const manifest = JSON.parse(
    await readFile(new URL("../extension/manifest.json", import.meta.url)),
  );
  const hex = createHash("sha256")
    .update(Buffer.from(manifest.key, "base64"))
    .digest("hex")
    .slice(0, 32);
  const id = [...hex].map((c) => "abcdefghijklmnop"[parseInt(c, 16)]).join("");
  const server = await readFile(
    new URL("../src/lms_telkom_mcp/api/access.py", import.meta.url),
    "utf8",
  );
  assert.ok(server.includes("chrome-extension://" + id));
  assert.ok(!manifest.permissions.includes("nativeMessaging"));
});

test("login redirects check guest state without initiating SSO", async (t) => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(options.redirect, "manual");
    calls.push(url);
    if (url.endsWith("/my/")) return { type: "opaqueredirect" };
    return {
      url,
      ok: true,
      headers: new Headers({ "Content-Type": "text/html" }),
      text: async () => '<body class="site notloggedin">',
    };
  });
  assert.equal(await browserStatus(), "EXPIRED");
  assert.deepEqual(calls, [
    "https://lms.telkomuniversity.ac.id/my/",
    "https://lms.telkomuniversity.ac.id/",
  ]);
});
