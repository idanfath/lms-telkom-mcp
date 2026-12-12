const messages = {
  SIGN_IN: [
    "Login Cloudflare diperlukan",
    "Login, lalu kembali ke sini untuk menghubungkan Brave.",
  ],
  PAIR_REQUIRED: [
    "Perangkat belum terhubung",
    "Hubungkan profil Brave ini ke server.",
  ],
  DEVICE_MISMATCH: [
    "Perangkat berbeda",
    "Server sudah dipasangkan dengan profil lain.",
  ],
  IDLE: [
    "Server terhubung",
    "Buka LMS untuk memeriksa sesi. Exam Mode nonaktif.",
  ],
  VALID: ["Sesi browser aktif", "Server terhubung. Exam Mode nonaktif."],
  RESTORED: [
    "Sesi dipulihkan",
    "Muat ulang tab LMS setelah menyimpan pekerjaan.",
  ],
  SESSION_EXPIRED: [
    "Sesi server tidak aktif",
    "Sinkronisasi tidak memicu login baru.",
  ],
  VALIDATION_FAILED: ["Validasi server gagal", "Sesi browser dipertahankan."],
  EXAM_MODE_ACTIVE: ["Exam Mode aktif", "Sinkronisasi diblokir sampai "],
  EXAM_CONFIG_INVALID: [
    "Jadwal tidak valid",
    "Perbaiki konfigurasi di server. Sinkronisasi diblokir.",
  ],
  UNKNOWN: ["Status sesi belum pasti", "Sesi browser dipertahankan."],
  DEFERRED: ["Sinkronisasi ditunda", "Status berubah saat pemeriksaan."],
  UNVERIFIED: ["Pemulihan belum terverifikasi", "Periksa halaman LMS."],
  UNAVAILABLE: ["Pemeriksaan gagal", "Periksa koneksi ke LMS dan server."],
};
const button = document.querySelector("#action");
function render({ code, until, checked }) {
  const [label, detail] = messages[code] || messages.UNAVAILABLE;
  document.querySelector("#label").textContent = label;
  document.querySelector("#detail").textContent = detail + (until || "");
  document.querySelector("#time").textContent =
    "Cek terakhir " + new Date(checked).toLocaleTimeString("id-ID");
  button.textContent = ["PAIR_REQUIRED", "SIGN_IN"].includes(code)
    ? "Hubungkan"
    : "Cek lagi";
}
async function refresh(mode) {
  button.disabled = true;
  try {
    render(await chrome.runtime.sendMessage(mode));
  } catch {
    render({ code: "UNAVAILABLE", checked: Date.now() });
  } finally {
    button.disabled = false;
  }
}
button.onclick = () =>
  refresh(button.textContent === "Hubungkan" ? "connect" : "check");
refresh("check");
