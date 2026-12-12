const messages = {
  UNCONFIGURED: [
    "neutral",
    "Atur server",
    "Masukkan alamat server dan izinkan akses di pengaturan.",
  ],
  SIGN_IN: [
    "warn",
    "Perlu login",
    "Login ke Cloudflare, lalu buka lagi popup ini.",
  ],
  PAIR_REQUIRED: [
    "neutral",
    "Hubungkan Brave",
    "Pasangkan profil ini dengan server untuk sinkronisasi sesi.",
  ],
  DEVICE_MISMATCH: [
    "warn",
    "Perangkat berbeda",
    "Gunakan profil Brave yang sudah terhubung ke server.",
  ],
  IDLE: [
    "neutral",
    "Menunggu LMS",
    "Buka tab LMS untuk memulai pengecekan otomatis.",
  ],
  VALID: ["good", "Sesi aktif", "Sesi dicek otomatis selama tab LMS terbuka."],
  RESTORED: [
    "good",
    "Sesi dipulihkan",
    "Simpan pekerjaan dulu, lalu muat ulang tab LMS.",
  ],
  SESSION_EXPIRED: [
    "warn",
    "Sesi kedaluwarsa",
    "Sesi LMS di server juga habis. Login ulang di LMS.",
  ],
  VALIDATION_FAILED: [
    "warn",
    "Validasi gagal",
    "Sesi server belum bisa dicek. Coba lagi nanti.",
  ],
  EXAM_MODE_ACTIVE: [
    "neutral",
    "Exam Mode aktif",
    "Sinkronisasi dijeda selama ujian.",
  ],
  EXAM_CONFIG_INVALID: [
    "error",
    "Jadwal bermasalah",
    "Sinkronisasi dijeda. Periksa jadwal ujian di server.",
  ],
  UNKNOWN: [
    "warn",
    "Sesi belum pasti",
    "Sesi browser tidak diubah. Periksa halaman LMS.",
  ],
  DEFERRED: [
    "neutral",
    "Sinkronisasi ditunda",
    "Status berubah saat dicek. Buka tab LMS dan coba lagi.",
  ],
  UNVERIFIED: [
    "warn",
    "Belum terverifikasi",
    "Periksa halaman LMS untuk memastikan sesi sudah pulih.",
  ],
  UNAVAILABLE: [
    "error",
    "Gagal mengecek",
    "Periksa koneksi internet dan coba lagi.",
  ],
};

const clock = new Intl.DateTimeFormat("id-ID", {
  timeZone: "Asia/Jakarta",
  timeStyle: "medium",
});
const examEnd = new Intl.DateTimeFormat("id-ID", {
  timeZone: "Asia/Jakarta",
  dateStyle: "medium",
  timeStyle: "short",
});

const check = document.querySelector("#check");
const connect = document.querySelector("#connect");
const login = document.querySelector("#login");
const server = document.querySelector("#server");
const exam = document.querySelector("#exam");

function render({ code, until, checked, origin, minutes }) {
  if (!Object.hasOwn(messages, code)) code = "UNAVAILABLE";
  const [tone, label, detail] = messages[code];
  const end = Date.parse(until);
  const inExam = code === "EXAM_MODE_ACTIVE";
  const setup = code === "UNCONFIGURED";
  const signedOut = code === "SIGN_IN" && Boolean(origin);
  const unavailable = code === "UNAVAILABLE";

  document.querySelector("#summary").dataset.tone = tone;
  document.querySelector("#label").textContent = label;
  document.querySelector("#detail").textContent =
    inExam && Number.isFinite(end)
      ? `Sinkronisasi dijeda sampai\n${examEnd.format(end)} WIB.`
      : detail;
  document.querySelector("#time").textContent = clock.format(checked) + " WIB";

  if (code === "VALID" && minutes)
    document.querySelector("#detail").textContent =
      `Sesi dicek otomatis tiap ${minutes} menit selama tab LMS terbuka.`;
  if (setup) server.textContent = "Belum diatur";
  else if (unavailable) server.textContent = "Belum diketahui";
  else if (signedOut) server.textContent = "Perlu login";
  else if (code === "PAIR_REQUIRED") server.textContent = "Siap dipasangkan";
  else if (code === "DEVICE_MISMATCH") server.textContent = "Profil berbeda";
  else server.textContent = "Terhubung";
  server.dataset.tone =
    setup || unavailable || signedOut || code === "DEVICE_MISMATCH"
      ? "warn"
      : "good";

  if (setup || unavailable || signedOut) exam.textContent = "Belum diketahui";
  else if (code === "EXAM_CONFIG_INVALID")
    exam.textContent = "Jadwal tidak valid";
  else exam.textContent = inExam ? "Aktif" : "Nonaktif";
  exam.dataset.tone = code === "EXAM_CONFIG_INVALID" ? "warn" : "";

  login.hidden = !signedOut;
  if (signedOut) login.href = origin + "/";
  else login.removeAttribute("href");
  connect.hidden = code !== "PAIR_REQUIRED";
}

async function refresh(mode) {
  const checkLabel = document.querySelector("#check-label");
  check.disabled = connect.disabled = true;
  checkLabel.textContent = "Mengecek…";
  if (mode === "connect") connect.textContent = "Menghubungkan…";
  try {
    render(await chrome.runtime.sendMessage(mode));
  } catch {
    render({ code: "UNAVAILABLE", checked: Date.now() });
  } finally {
    check.disabled = connect.disabled = false;
    checkLabel.textContent = "Cek lagi";
    connect.textContent = "Hubungkan";
  }
}

document.querySelector("#settings").onclick = () =>
  chrome.runtime.openOptionsPage();
check.onclick = () => refresh("check");
connect.onclick = () => refresh("connect");
refresh("check");
