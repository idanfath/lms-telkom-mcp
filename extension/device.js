// Private keys never leave the browser. IndexedDB stores non-exportable CryptoKeys.
function request(op) {
  return new Promise((resolve, reject) => {
    op.onsuccess = () => resolve(op.result);
    op.onerror = () => reject(op.error);
  });
}

export async function device(slot, create = false) {
  const open = indexedDB.open("lms-sync", 1);
  open.onupgradeneeded = () => open.result.createObjectStore("identity");
  const db = await request(open);
  try {
    const store = (mode) =>
      db.transaction("identity", mode).objectStore("identity");
    let keys = await request(store("readonly").get(slot));
    if (!keys && create) {
      keys = await crypto.subtle.generateKey(
        {
          name: "RSA-OAEP",
          modulusLength: 3072,
          publicExponent: new Uint8Array([1, 0, 1]),
          hash: "SHA-256",
        },
        false,
        ["encrypt", "decrypt"],
      );
      await request(store("readwrite").add(keys, slot));
    }
    if (!keys) return null;
    const der = await crypto.subtle.exportKey("spki", keys.publicKey);
    return {
      public_key: btoa(String.fromCharCode(...new Uint8Array(der))),
      key: keys.privateKey,
    };
  } finally {
    db.close();
  }
}

export async function openReply(key, sealed, nonce) {
  const bytes = Uint8Array.from(atob(sealed), (ch) => ch.charCodeAt(0));
  const plain = await crypto.subtle.decrypt({ name: "RSA-OAEP" }, key, bytes);
  const reply = JSON.parse(new TextDecoder().decode(plain));
  if (
    reply.nonce !== nonce ||
    !Number.isInteger(reply.expires) ||
    reply.expires * 1000 <= Date.now() ||
    typeof reply.session !== "string" ||
    !/^[a-zA-Z0-9_-]+$/.test(reply.session)
  ) {
    throw new Error("Invalid sync reply");
  }
  return reply;
}
