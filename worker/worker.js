/**
 * HomeChecker: Cloudflare Worker, «приймальня» Telegram-бота.
 *
 * - приймає всі повідомлення Telegram (webhook) і відповідає одразу:
 *   статус і графіки беруться з останнього «знімка», який надсилає GitHub Actions;
 * - зберігає підписників і знімки в базі D1 (прив'язка DB);
 * - розсилає сповіщення, коли GitHub Actions повідомляє про зміну стану;
 * - кожні 5 хв запускає GitHub Actions (Cron Trigger) і стежить, чи приходять знімки;
 * - якщо знімки надсилає домашній ноутбук (source: "laptop", щохвилини), GitHub Actions
 *   не запускається, а сторож попереджає, коли дім перестав виходити на зв'язок.
 *
 * Секрети Worker: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, INGEST_SECRET, GITHUB_TOKEN,
 * INVITE_CODE (необов'язково). Змінна: GITHUB_REPO (напр. Mykisman/HomeCheker).
 */

const TZ = "Europe/Kyiv";
const STALE_MS = 15 * 60 * 1000;      // після цього статус позначається як застарілий
const WATCHDOG_MS = 20 * 60 * 1000;   // після цього власник отримує попередження
const LAPTOP_STALE_MS = 3 * 60 * 1000;    // ноутбук надсилає знімок щохвилини
const LAPTOP_WATCHDOG_MS = 5 * 60 * 1000;
const INVITE_RE = /^[A-Za-z0-9_-]{8,64}$/;

// ---------- тексти, кнопки, меню ----------

const BUTTONS = {
  "💡 Статус": "/status",
  "🔋 Станція": "/station",
  "🔌 Мережа": "/grid",
  "⚠️ Журнал": "/journal",
  "📊 Сьогодні": "/today",
  "📅 Вчора": "/yesterday",
  "📈 Тиждень": "/week",
  "❓ Довідка": "/help",
  "👥 Підписники": "/users",
  "🔗 Запрошення": "/invite",
};

function keyboard(owner) {
  const rows = [["💡 Статус", "🔋 Станція", "🔌 Мережа"], ["📊 Сьогодні", "📅 Вчора", "📈 Тиждень"]];
  if (owner) rows.push(["⚠️ Журнал", "👥 Підписники", "🔗 Запрошення"]);
  rows.push(["❓ Довідка"]);
  return {
    keyboard: rows.map((r) => r.map((text) => ({ text }))),
    resize_keyboard: true,
    is_persistent: true,
    input_field_placeholder: "Оберіть дію внизу",
  };
}
const REMOVE_KEYBOARD = { remove_keyboard: true };

const MENU_COMMON = [
  ["status", "Чи є світло зараз, заряд і режим станції"],
  ["station", "Усе про станцію"],
  ["grid", "Мережа: напруга, споживання, відключення"],
  ["today", "Графік за сьогодні"],
  ["yesterday", "Графік за вчора"],
  ["week", "Графік за 7 днів"],
  ["day", "Графік за день, напр. /day 05.12"],
  ["help", "Довідка"],
];
const MENU_SUBSCRIBER = [...MENU_COMMON, ["stop", "Відписатися від сповіщень"]];
const MENU_OWNER = [
  ...MENU_COMMON,
  ["journal", "Журнал аварій станції й розетки"],
  ["users", "Список підписників"],
  ["invite", "Посилання-запрошення"],
  ["remove", "Видалити підписника, напр. /remove 2"],
];

const HELP_COMMANDS =
  "Я стежу, чи є вдома світло, і пишу, коли воно зникає та з'являється.\n\n" +
  "Кнопки внизу та команди:\n" +
  "💡 Статус (/status): чи є світло, режим станції, заряд і навантаження\n" +
  "🔋 Станція (/station): заряд, батарея, мережа, прилади, розклад\n" +
  "🔌 Мережа (/grid): напруга, струм, споживання, останні відключення\n" +
  "📊 Сьогодні (/today): графік за сьогодні: світло та режим станції\n" +
  "📅 Вчора (/yesterday): графік за вчора\n" +
  "📈 Тиждень (/week): графік за останні 7 днів\n" +
  "/day 05.12: графік за вказаний день (також 2026-12-05)\n" +
  "❓ Довідка (/help): ця довідка\n";
const HELP_NOTE =
  "\n⏱ Як це працює: на кнопки й команди я відповідаю одразу. Світло визначає розумна розетка " +
  "перед станцією, дані з дому приходять щохвилини, тож сповіщення про зміну стану надходять " +
  "за 1–2 хв. Статус також показує заряд станції та час, на який його вистачить.";
const HELP_SUBSCRIBER = HELP_COMMANDS + "/stop: відписатися від сповіщень\n" + HELP_NOTE;
const HELP_OWNER =
  HELP_COMMANDS +
  "⚠️ Журнал (/journal): аварії станції й розетки за сьогодні\n" +
  "\nКерування підписниками:\n" +
  "👥 Підписники (/users): список підписників\n" +
  "🔗 Запрошення (/invite): посилання для підписки\n" +
  "/remove 2: видалити підписника за номером зі списку\n" +
  HELP_NOTE;
const PRIVATE_TEXT =
  "Це приватний бот: він повідомляє, чи є світло в конкретному домі.\n" +
  "Щоб підписатися, попросіть у власника посилання-запрошення.";

// ---------- час ----------

function kyivParts(d) {
  const f = new Intl.DateTimeFormat("en-GB", {
    timeZone: TZ, year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  return Object.fromEntries(f.formatToParts(d).map((p) => [p.type, p.value]));
}
const kyivDate = (d) => { const p = kyivParts(d); return `${p.year}-${p.month}-${p.day}`; };

function fmtTime(d, now) {
  const p = kyivParts(d);
  const hm = `${p.hour}:${p.minute}`;
  return kyivDate(d) === kyivDate(now) ? hm : `${p.day}.${p.month} ${hm}`;
}

function fmtDuration(ms) {
  const minutes = Math.round(ms / 60000);
  const days = Math.floor(minutes / 1440);
  const hours = Math.floor((minutes % 1440) / 60);
  const mins = minutes % 60;
  const parts = [];
  if (days) parts.push(`${days} д`);
  if (hours) parts.push(`${hours} год`);
  if (mins || !parts.length) parts.push(`${mins} хв`);
  return parts.join(" ");
}

function addDays(iso, n) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d + n)).toISOString().slice(0, 10);
}

function validDate(y, m, d) {
  const dt = new Date(Date.UTC(y, m - 1, d));
  if (dt.getUTCFullYear() !== y || dt.getUTCMonth() !== m - 1 || dt.getUTCDate() !== d) return null;
  return dt.toISOString().slice(0, 10);
}

/** '2026-12-05', '05.12.2026', '5.12'. Без року: найближча дата в минулому. */
function parseDay(text, todayIso) {
  text = text.trim();
  let r = null;
  if (/^\d{4}-\d{1,2}-\d{1,2}$/.test(text)) {
    const [y, m, d] = text.split("-").map(Number);
    r = validDate(y, m, d);
  } else {
    const parts = text.split(".").filter(Boolean);
    if (parts.length && parts.every((p) => /^\d+$/.test(p))) {
      const n = parts.map(Number);
      if (n.length === 3) r = validDate(n[2] < 100 ? n[2] + 2000 : n[2], n[1], n[0]);
      if (n.length === 2) {
        const year = Number(todayIso.slice(0, 4));
        r = validDate(year, n[1], n[0]);
        if (r && r > todayIso) r = validDate(year - 1, n[1], n[0]);
      }
    }
  }
  return r;
}

const shortDate = (iso) => `${iso.slice(8, 10)}.${iso.slice(5, 7)}`;

// ---------- сховище ----------

let schemaReady = false;
async function ensureSchema(env) {
  if (schemaReady) return;
  await env.DB.batch([
    env.DB.prepare("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"),
    env.DB.prepare("CREATE TABLE IF NOT EXISTS charts (key TEXT PRIMARY KEY, png BLOB, caption TEXT, updated_at TEXT)"),
    env.DB.prepare("CREATE TABLE IF NOT EXISTS subscribers (chat_id TEXT PRIMARY KEY, name TEXT, since TEXT)"),
    env.DB.prepare("CREATE TABLE IF NOT EXISTS chart_requests (day TEXT, chat_id TEXT, created_at TEXT, PRIMARY KEY (day, chat_id))"),
  ]);
  schemaReady = true;
}

async function getMeta(env, key) {
  const row = await env.DB.prepare("SELECT value FROM meta WHERE key = ?").bind(key).first();
  return row ? row.value : null;
}
const setMeta = (env, key, value) =>
  env.DB.prepare("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value")
    .bind(key, value).run();
const delMeta = (env, key) => env.DB.prepare("DELETE FROM meta WHERE key = ?").bind(key).run();

async function getSnapshot(env) {
  const v = await getMeta(env, "snapshot");
  return v ? JSON.parse(v) : null;
}

const getSub = (env, chatId) => env.DB.prepare("SELECT * FROM subscribers WHERE chat_id = ?").bind(chatId).first();
async function listSubs(env) {
  const { results } = await env.DB.prepare("SELECT * FROM subscribers ORDER BY since, chat_id").all();
  return results || [];
}
const removeSub = (env, chatId) => env.DB.prepare("DELETE FROM subscribers WHERE chat_id = ?").bind(chatId).run();

const getChart = (env, key) => env.DB.prepare("SELECT png, caption FROM charts WHERE key = ?").bind(key).first();
const putChart = (env, key, png, caption, now) =>
  env.DB.prepare("INSERT INTO charts (key, png, caption, updated_at) VALUES (?, ?, ?, ?) " +
    "ON CONFLICT(key) DO UPDATE SET png = excluded.png, caption = excluded.caption, updated_at = excluded.updated_at")
    .bind(key, png, caption, now.toISOString());

// ---------- Telegram ----------

class TgError extends Error {
  constructor(method, code, description) {
    super(`${method}: ${code}: ${description}`);
    this.code = code;
    this.description = description || "";
  }
  /** Користувач заблокував бота, видалив акаунт або бота вилучили з групи. */
  get gone() {
    return this.code === 403 || (this.code === 400 && /chat not found/i.test(this.description));
  }
}

const tgBase = (env) => `${env.TELEGRAM_API || "https://api.telegram.org"}/bot${env.TELEGRAM_BOT_TOKEN}`;

async function tgCall(env, method, init) {
  const r = await fetch(`${tgBase(env)}/${method}`, { method: "POST", ...init });
  const j = await r.json().catch(() => ({}));
  if (!j.ok) throw new TgError(method, j.error_code || r.status, j.description);
  return j.result;
}
const tg = (env, method, params) =>
  tgCall(env, method, { headers: { "content-type": "application/json" }, body: JSON.stringify(params) });

function sendMessage(env, chatId, text, markup) {
  const params = { chat_id: chatId, text: text.slice(0, 4000), disable_web_page_preview: true };
  if (markup) params.reply_markup = markup;
  return tg(env, "sendMessage", params);
}

function sendPhoto(env, chatId, png, caption, markup) {
  const fd = new FormData();
  fd.append("chat_id", chatId);
  fd.append("caption", (caption || "").slice(0, 1024));
  if (markup) fd.append("reply_markup", JSON.stringify(markup));
  fd.append("photo", new Blob([new Uint8Array(png)], { type: "image/png" }), "chart.png");
  return tgCall(env, "sendPhoto", { body: fd });
}

const ownerId = (env) => String(env.TELEGRAM_CHAT_ID).trim();
const notifyOwner = (env, text) =>
  sendMessage(env, ownerId(env), text, keyboard(true)).catch((e) => console.error("owner notify", e.message));

/** Надсилає deliver(chatId, markup) власнику (якщо треба) і всім підписникам. */
async function fanOut(env, skipOwner, deliver) {
  let ownerOk = skipOwner;
  if (!skipOwner) {
    try {
      await deliver(ownerId(env), keyboard(true));
      ownerOk = true;
    } catch (e) {
      console.error("owner delivery", e.message);
    }
  }
  for (const sub of await listSubs(env)) {
    try {
      await deliver(sub.chat_id, keyboard(false));
    } catch (e) {
      if (e instanceof TgError && e.gone) {
        await removeSub(env, sub.chat_id);
        await notifyOwner(env, `👤 ${sub.name} заблокував бота або видалив чат, тому його прибрано зі списку підписників.`);
      } else {
        console.error("subscriber delivery", e.message);
      }
    }
  }
  return ownerOk;
}

// ---------- безпека ----------

function safeEqual(a, b) {
  const ea = new TextEncoder().encode(String(a));
  const eb = new TextEncoder().encode(String(b));
  if (ea.length !== eb.length) return false;
  return crypto.subtle.timingSafeEqual(ea, eb);
}

async function webhookSecret(env) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode("tg-webhook:" + env.INGEST_SECRET));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function authorized(request, env) {
  const h = request.headers.get("authorization") || "";
  return Boolean(env.INGEST_SECRET) && safeEqual(h, `Bearer ${env.INGEST_SECRET}`);
}

const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), { status, headers: { "content-type": "application/json" } });

// ---------- GitHub ----------

async function dispatchWorkflow(env) {
  if (!env.GITHUB_TOKEN || !env.GITHUB_REPO) return false;
  const api = env.GITHUB_API || "https://api.github.com";
  const r = await fetch(`${api}/repos/${env.GITHUB_REPO}/actions/workflows/${env.WORKFLOW || "check.yml"}/dispatches`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${env.GITHUB_TOKEN}`,
      accept: "application/vnd.github+json",
      "content-type": "application/json",
      "user-agent": "HomeChecker-Worker",
    },
    body: JSON.stringify({ ref: env.GITHUB_REF || "main" }),
  });
  if (!r.ok) console.error("dispatch failed", r.status, await r.text().catch(() => ""));
  return r.ok;
}

// ---------- статус ----------

async function statusText(env, now) {
  const snap = await getSnapshot(env);
  if (!snap || !snap.status) return "Ще немає даних: перша перевірка не завершилась. Зачекайте кілька хвилин.";
  const since = new Date(snap.since);
  const icon = snap.status === "online" ? "💡 Світло є" : "🔌 Світла немає";
  let text = `${icon} з ${fmtTime(since, now)} (${fmtDuration(now - since)})`;

  const laptop = snap.source === "laptop";
  const checked = snap.checked_at ? new Date(snap.checked_at) : null;
  const received = snap.received_at ? new Date(snap.received_at) : null;
  let todayOnline = Number(snap.today_online || 0) * 1000;
  if (snap.today !== kyivDate(now)) {
    const p = kyivParts(now);
    todayOnline = snap.status === "online" ? ((+p.hour * 60 + +p.minute) * 60 + +p.second) * 1000 : 0;
  } else if (snap.status === "online" && snap.run_at) {
    todayOnline += Math.max(0, now - new Date(snap.run_at));
  }
  text += `\nСьогодні світло було ${fmtDuration(todayOnline)}`;

  if (laptop && snap.station_text && received && now - received < LAPTOP_WATCHDOG_MS) {
    text += `\n\n${snap.station_text}`;
  }
  if (checked) text += `\n\n🕒 ${laptop ? "Дані на" : "Перевірено о"} ${fmtTime(checked, now)}`;
  if (laptop && received && now - received >= LAPTOP_STALE_MS) {
    text += `\n⚠️ Дім не виходить на зв'язок з ${fmtTime(received, now)}: імовірно, вдома немає інтернету або вимкнувся ноутбук. Стан світла може бути застарілим.`;
  } else if (snap.check_error_since) {
    text += `\n⚠️ Сервіс перевірки не працює з ${fmtTime(new Date(snap.check_error_since), now)}, тому стан може бути застарілим.`;
  } else if (!laptop && (!checked || now - checked > STALE_MS)) {
    text += "\n⚠️ Перевірка давно не запускалась, тому стан може бути застарілим.";
  }
  return text;
}

/** Тексти /station, /grid, /journal: їх щохвилини готує ноутбук із даних панелі. */
async function panelText(env, now, key) {
  const snap = await getSnapshot(env);
  if (!snap || snap.source !== "laptop") return "Ці дані надходять лише з домашнього ноутбука, а він ще не під'єднаний.";
  const received = snap.received_at ? new Date(snap.received_at) : null;
  const text = snap.texts && snap.texts[key];
  if (!text) return "Даних поки немає: зачекайте хвилину.";
  if (received && now - received >= LAPTOP_STALE_MS) {
    return `⚠️ Дім не виходить на зв'язок з ${fmtTime(received, now)}. Останні відомі дані:\n\n${text}`;
  }
  return text;
}

// ---------- команди ----------

function displayName(chat, msg) {
  if (chat.type !== "private" && chat.title) return `група «${chat.title}»`;
  const u = msg.from || chat;
  let name = [u.first_name, u.last_name].filter(Boolean).join(" ") || "Без імені";
  if (u.username) name += ` (@${u.username})`;
  return name;
}

async function sendChart(env, chatId, key, markup) {
  const row = await getChart(env, key);
  if (!row) {
    await sendMessage(env, chatId, "Графік ще не готовий: зачекайте до наступної перевірки (≈5 хв).", markup);
    return;
  }
  await sendPhoto(env, chatId, row.png, row.caption, markup);
}

async function handleCommand(env, now, chatId, cmd, args, markup, help) {
  const today = kyivDate(now);
  if (cmd === "/status") return sendMessage(env, chatId, await statusText(env, now), markup);
  if (cmd === "/station") return sendMessage(env, chatId, await panelText(env, now, "station"), markup);
  if (cmd === "/grid") return sendMessage(env, chatId, await panelText(env, now, "grid"), markup);
  if (cmd === "/today") return sendChart(env, chatId, "today", markup);
  if (cmd === "/yesterday") return sendChart(env, chatId, "yesterday", markup);
  if (cmd === "/week") return sendChart(env, chatId, "week", markup);
  if (cmd === "/day") {
    if (!args.length) return sendMessage(env, chatId, "Вкажіть дату, наприклад: /day 05.12 або /day 2026-12-05", markup);
    const day = parseDay(args[0], today);
    if (!day) return sendMessage(env, chatId, `Не розумію дату «${args[0]}». Приклад: /day 05.12`, markup);
    if (day > today) return sendMessage(env, chatId, "Ця дата ще не настала 🙂", markup);
    if (day === today) return sendChart(env, chatId, "today", markup);
    if (day === addDays(today, -1)) return sendChart(env, chatId, "yesterday", markup);
    const row = await getChart(env, `day:${day}`);
    if (row) return sendPhoto(env, chatId, row.png, row.caption, markup);
    await env.DB.prepare("INSERT OR IGNORE INTO chart_requests (day, chat_id, created_at) VALUES (?, ?, ?)")
      .bind(day, chatId, now.toISOString()).run();
    if ((await getSnapshot(env))?.source !== "laptop") await dispatchWorkflow(env);
    return sendMessage(env, chatId, `⏳ Готую графік за ${shortDate(day)}, надішлю протягом 1–2 хв.`, markup);
  }
  return sendMessage(env, chatId, help, markup);
}

async function handleOwnerCommand(env, now, cmd, args) {
  const owner = ownerId(env);
  const kb = keyboard(true);
  if (cmd === "/invite") {
    const code = (env.INVITE_CODE || "").trim();
    if (!code) {
      return sendMessage(env, owner, "Запрошення вимкнені. Додайте у Worker секрет INVITE_CODE " +
        "(8–64 символи: латинські літери, цифри, _ або -).", kb);
    }
    if (!INVITE_RE.test(code)) {
      return sendMessage(env, owner, "Секрет INVITE_CODE має містити 8–64 символи: латинські літери, " +
        "цифри, _ або -. Змініть його в налаштуваннях Worker.", kb);
    }
    let username = await getMeta(env, "bot_username");
    if (!username) {
      username = (await tg(env, "getMe", {})).username;
      await setMeta(env, "bot_username", username);
    }
    return sendMessage(env, owner,
      "Посилання для підписки на сповіщення:\n" +
      `https://t.me/${username}?start=${code}\n\n` +
      "Надсилайте його лише тим, кому довіряєте: підписатися зможе будь-хто, хто його має. " +
      "Щоб скасувати посилання, змініть секрет INVITE_CODE у налаштуваннях Worker " +
      "(наявні підписники залишаться).", kb);
  }
  const subs = await listSubs(env);
  if (cmd === "/users") {
    if (!subs.length) return sendMessage(env, owner, "Підписників поки немає. Надішліть /invite, щоб отримати посилання.", kb);
    const lines = subs.map((s, i) => `${i + 1}. ${s.name} (з ${fmtTime(new Date(s.since), now)})`);
    return sendMessage(env, owner, `Підписники (${subs.length}):\n${lines.join("\n")}\n\nВидалити: /remove <номер>`, kb);
  }
  if (cmd === "/remove") {
    const n = Number(args[0]);
    if (!/^\d+$/.test(args[0] || "") || n < 1 || n > subs.length) {
      return sendMessage(env, owner, "Вкажіть номер зі списку /users, наприклад: /remove 2", kb);
    }
    const sub = subs[n - 1];
    await removeSub(env, sub.chat_id);
    await sendMessage(env, owner, `Підписника «${sub.name}» видалено.`, kb);
    await sendMessage(env, sub.chat_id, "Власник бота відключив вам сповіщення про світло.", REMOVE_KEYBOARD).catch(() => {});
  }
}

async function handleMessage(env, now, msg) {
  const chat = msg.chat || {};
  const chatId = String(chat.id);
  let text = (msg.text || "").trim();
  if (!text || chat.id === undefined) return;
  text = BUTTONS[text] || text;
  const parts = text.split(/\s+/);
  const cmd = parts[0].split("@")[0].toLowerCase();
  const args = parts.slice(1);
  const isOwner = chatId === ownerId(env);

  if (isOwner || (await getSub(env, chatId))) {
    const kb = keyboard(isOwner);
    if (isOwner && ["/invite", "/users", "/remove"].includes(cmd)) return handleOwnerCommand(env, now, cmd, args);
    if (isOwner && cmd === "/journal") return sendMessage(env, chatId, await panelText(env, now, "journal"), kb);
    if (cmd === "/stop") {
      if (isOwner) {
        return sendMessage(env, chatId, "Ви власник бота, тому сповіщення приходять вам завжди.", kb);
      }
      await removeSub(env, chatId);
      return sendMessage(env, chatId, "Ви відписалися від сповіщень. Щоб повернутися, " +
        "відкрийте посилання-запрошення ще раз.", REMOVE_KEYBOARD);
    }
    return handleCommand(env, now, chatId, cmd, args, kb, isOwner ? HELP_OWNER : HELP_SUBSCRIBER);
  }

  const code = (env.INVITE_CODE || "").trim();
  if (cmd === "/start" && args.length && code && safeEqual(args[0], code)) {
    const name = displayName(chat, msg);
    await env.DB.prepare("INSERT OR REPLACE INTO subscribers (chat_id, name, since) VALUES (?, ?, ?)")
      .bind(chatId, name, now.toISOString()).run();
    const count = (await listSubs(env)).length;
    await sendMessage(env, chatId, "✅ Ви підписалися на сповіщення про світло.\n\n" +
      (await statusText(env, now)) + "\n\n" + HELP_SUBSCRIBER, keyboard(false));
    await notifyOwner(env, `👤 Новий підписник: ${name}. Усього підписників: ${count}.`);
    return;
  }
  return sendMessage(env, chatId, PRIVATE_TEXT, REMOVE_KEYBOARD);
}

async function handleTelegram(request, env) {
  const secret = request.headers.get("x-telegram-bot-api-secret-token") || "";
  if (!safeEqual(secret, await webhookSecret(env))) return new Response("forbidden", { status: 403 });
  const update = await request.json().catch(() => ({}));
  const msg = update.message;
  if (!msg) return new Response("ok");
  const chatId = String((msg.chat || {}).id);
  try {
    await handleMessage(env, new Date(), msg);
  } catch (e) {
    if (e instanceof TgError && e.gone && chatId !== ownerId(env)) await removeSub(env, chatId);
    else console.error("handle message", e && e.stack ? e.stack : e);
  }
  // завжди 200: інакше Telegram повторюватиме те саме повідомлення
  return new Response("ok");
}

// ---------- API для GitHub Actions ----------

/** Знімок після кожної перевірки: стан + свіжі графіки. Відповідає списком замовлених днів. */
async function apiSnapshot(request, env) {
  const now = new Date();
  const form = await request.formData();
  const snap = JSON.parse(form.get("snapshot") || "{}");
  const prev = (await getSnapshot(env)) || {};
  if (!snap.checked_at) snap.checked_at = prev.checked_at || null;
  snap.received_at = now.toISOString();

  const stmts = [
    env.DB.prepare("INSERT INTO meta (key, value) VALUES ('snapshot', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value")
      .bind(JSON.stringify(snap)),
  ];
  for (const [field, value] of form.entries()) {
    if (!field.startsWith("chart:") || typeof value === "string") continue;
    const key = field.slice(6);
    const caption = form.get(`caption:${key}`) || "";
    stmts.push(putChart(env, key, await value.arrayBuffer(), caption, now));
  }
  const subs = form.get("subscribers");
  if (subs) {
    for (const [chatId, item] of Object.entries(JSON.parse(subs))) {
      stmts.push(env.DB.prepare("INSERT OR IGNORE INTO subscribers (chat_id, name, since) VALUES (?, ?, ?)")
        .bind(String(chatId), item.name || "Без імені", item.since || now.toISOString()));
    }
  }
  await env.DB.batch(stmts);

  const alerted = await getMeta(env, "watchdog_alerted");
  if (alerted) {
    await delMeta(env, "watchdog_alerted");
    await notifyOwner(env, snap.source === "laptop"
      ? `✅ Дім знову на зв'язку. Зв'язку не було ${fmtDuration(now - new Date(prev.received_at || alerted))}.`
      : "✅ Перевірка світла знову запускається.");
  }
  const { results } = await env.DB.prepare("SELECT DISTINCT day FROM chart_requests ORDER BY day").all();
  return json({ ok: true, requests: (results || []).map((r) => r.day) });
}

/** Графік за замовлений день: зберегти й надіслати всім, хто його чекає. */
async function apiChart(request, env) {
  const now = new Date();
  const form = await request.formData();
  const day = String(form.get("day") || "");
  const file = form.get("png");
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || !file || typeof file === "string") return json({ ok: false }, 400);
  const png = await file.arrayBuffer();
  const caption = form.get("caption") || "";
  await putChart(env, `day:${day}`, png, caption, now).run();
  const { results } = await env.DB.prepare("SELECT chat_id FROM chart_requests WHERE day = ?").bind(day).all();
  for (const { chat_id } of results || []) {
    const isOwner = chat_id === ownerId(env);
    if (!isOwner && !(await getSub(env, chat_id))) continue;
    await sendPhoto(env, chat_id, png, caption, keyboard(isOwner)).catch((e) => console.error("chart delivery", e.message));
  }
  await env.DB.prepare("DELETE FROM chart_requests WHERE day = ?").bind(day).run();
  return json({ ok: true, delivered: (results || []).length });
}

/** Розсилка від GitHub Actions: текст або графік із бази. */
async function apiBroadcast(request, env) {
  const body = await request.json();
  let deliver;
  if (body.chart) {
    const row = await getChart(env, body.chart);
    if (!row) return json({ ok: false, error: "chart not found" }, 404);
    const caption = body.caption || row.caption;
    deliver = (chatId, markup) => sendPhoto(env, chatId, row.png, caption, markup);
  } else if (body.text) {
    deliver = (chatId, markup) => sendMessage(env, chatId, body.text, markup);
  } else {
    return json({ ok: false, error: "empty" }, 400);
  }
  const ownerOk = await fanOut(env, Boolean(body.skip_owner), deliver);
  return json({ ok: true, owner_ok: ownerOk });
}

/** Підключає webhook і меню команд. Викликається один раз після налаштування. */
async function setup(request, env) {
  const origin = new URL(request.url).origin;
  await tg(env, "setWebhook", {
    url: `${origin}/telegram`,
    secret_token: await webhookSecret(env),
    allowed_updates: ["message"],
  });
  await tg(env, "setMyCommands", { commands: MENU_SUBSCRIBER.map(([command, description]) => ({ command, description })) });
  await tg(env, "setMyCommands", {
    commands: MENU_OWNER.map(([command, description]) => ({ command, description })),
    scope: { type: "chat", chat_id: Number(ownerId(env)) },
  });
  const me = await tg(env, "getMe", {});
  await setMeta(env, "bot_username", me.username);
  const info = await tg(env, "getWebhookInfo", {});
  return json({ ok: true, bot: me.username, webhook: info.url, pending_updates: info.pending_update_count });
}

async function teardown(env) {
  await tg(env, "deleteWebhook", {});
  return json({ ok: true, webhook: "deleted" });
}

// ---------- розклад ----------

async function watchdog(env, now) {
  const snap = await getSnapshot(env);
  if (!snap || !snap.received_at) return;
  const last = new Date(snap.received_at);
  const laptop = snap.source === "laptop";
  if (now - last < (laptop ? LAPTOP_WATCHDOG_MS : WATCHDOG_MS) || (await getMeta(env, "watchdog_alerted"))) return;
  await setMeta(env, "watchdog_alerted", now.toISOString());
  if (laptop) {
    // Сам ноутбук на батареї, роутер живиться від станції: найчастіше причина — немає інтернету.
    await notifyOwner(env,
      `⚠️ Дім не на зв'язку з ${fmtTime(last, now)} (${fmtDuration(now - last)}). ` +
      "Імовірно, вдома зник інтернет або вимкнувся ноутбук, тому стан світла й станції невідомий. " +
      "Щойно зв'язок повернеться, я напишу.");
    return;
  }
  await notifyOwner(env,
    `⚠️ Перевірка світла не запускалась з ${fmtTime(last, now)} (${fmtDuration(now - last)}). ` +
    "Стан у статусі може бути застарілим. Перевірте вкладку Actions на GitHub і секрет GITHUB_TOKEN у Worker.");
}

async function cleanup(env, now) {
  const monthAgo = new Date(now - 30 * 86400000).toISOString();
  const dayAgo = new Date(now - 86400000).toISOString();
  await env.DB.batch([
    env.DB.prepare("DELETE FROM charts WHERE key LIKE 'day:%' AND updated_at < ?").bind(monthAgo),
    env.DB.prepare("DELETE FROM chart_requests WHERE created_at < ?").bind(dayAgo),
  ]);
}

// ---------- точка входу ----------

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    try {
      await ensureSchema(env);
      if (request.method === "POST" && url.pathname === "/telegram") return await handleTelegram(request, env);
      if (request.method === "POST" && url.pathname.startsWith("/api/")) {
        if (!authorized(request, env)) return json({ ok: false, error: "unauthorized" }, 401);
        if (url.pathname === "/api/snapshot") return await apiSnapshot(request, env);
        if (url.pathname === "/api/chart") return await apiChart(request, env);
        if (url.pathname === "/api/broadcast") return await apiBroadcast(request, env);
        if (url.pathname === "/api/setup") return await setup(request, env);
        if (url.pathname === "/api/teardown") return await teardown(env);
        if (url.pathname === "/api/run") return json({ ok: await dispatchWorkflow(env) });
      }
      if (request.method === "GET" && url.pathname === "/") {
        return new Response("HomeChecker Worker працює.", { headers: { "content-type": "text/plain; charset=utf-8" } });
      }
      return new Response("not found", { status: 404 });
    } catch (e) {
      console.error("fetch", e && e.stack ? e.stack : e);
      return json({ ok: false, error: String(e && e.message ? e.message : e) }, 500);
    }
  },

  async scheduled(event, env, ctx) {
    const now = new Date();
    await ensureSchema(env);
    // Коли дані надсилає ноутбук, GitHub Actions більше не потрібен.
    const fromLaptop = (await getSnapshot(env))?.source === "laptop";
    ctx.waitUntil(Promise.allSettled([fromLaptop ? null : dispatchWorkflow(env), watchdog(env, now), cleanup(env, now)]));
  },
};
