#!/usr/bin/env node
/* Trusted production-preview smoke; зависимости берутся только из target. */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");

function args() {
  const result = {
    workdir: "",
    basePath: "",
    liveUrl: "",
    htmlFile: "",
    renderTimeout: 20000,
    settleTimeout: 10000,
  };
  for (let i = 2; i < process.argv.length; i += 2) {
    const key = process.argv[i];
    const value = process.argv[i + 1];
    if (key === "--workdir") result.workdir = value;
    if (key === "--base-path") result.basePath = value;
    if (key === "--live-url") result.liveUrl = value;
    if (key === "--html-file") result.htmlFile = value;
    if (key === "--render-timeout") result.renderTimeout = Number(value) || 20000;
    if (key === "--settle-timeout") result.settleTimeout = Number(value) || 10000;
  }
  if (result.htmlFile) return result;
  if (!result.liveUrl && (!result.workdir || !result.basePath)) {
    throw new Error("usage: node_vite_smoke.cjs --workdir DIR --base-path /repo/ [--live-url URL]");
  }
  return result;
}

function artifactsDir() {
  const dir = path.join(process.env.RUNNER_TEMP || "/tmp", "verify-artifacts");
  fs.mkdirSync(dir, { recursive: true });
  return dir;
}

function saveDiagnostics(name, data) {
  fs.writeFileSync(path.join(artifactsDir(), name), JSON.stringify(data, null, 2));
}

// Preview запускается из scripts.preview, а при его отсутствии — локальным
// vite binary: target не обязан объявлять preview script (#172). Явная ошибка
// вместо 30-секундного `fetch failed`, если запускать нечего.
function previewCommand(workdir) {
  let scripts = {};
  try {
    const packageData = JSON.parse(
      fs.readFileSync(path.join(workdir, "package.json"), "utf8"),
    );
    scripts = (packageData && packageData.scripts) || {};
  } catch (_) {
    scripts = {};
  }
  if (String(scripts.preview || "").trim()) {
    return {
      command: "npm",
      args: ["run", "preview", "--", "--host", "127.0.0.1", "--port", "4173"],
    };
  }
  const viteBin = path.join(workdir, "node_modules", ".bin", "vite");
  if (fs.existsSync(viteBin)) {
    return { command: viteBin, args: ["preview", "--host", "127.0.0.1", "--port", "4173"] };
  }
  throw new Error(
    `preview unavailable: package.json has no "preview" script and no local vite binary in ${workdir}`,
  );
}

function startPreview(workdir) {
  const spec = previewCommand(workdir);
  const env = {
    PATH: process.env.PATH || "/usr/bin:/bin",
    HOME: process.env.HOME || "/tmp",
    LANG: process.env.LANG || "C.UTF-8",
    CI: "1",
  };
  const child = spawn(spec.command, spec.args, {
    cwd: workdir,
    env,
    detached: true,
    stdio: ["ignore", "ignore", "pipe"],
  });
  let stderr = "";
  child.stderr.on("data", (chunk) => {
    stderr = (stderr + String(chunk)).slice(-4000);
  });
  // Падение preview не должно ждать waitHttp: возвращаем один понятный отказ.
  const failure = new Promise((_, reject) => {
    child.on("error", (error) => {
      reject(new Error(`preview failed to start: ${error.message}`));
    });
    child.on("close", (code, signal) => {
      // stderr preview — свободный текст процесса target'а: чистим URL-токены,
      // как в diagnostics-артефакте ниже.
      const detail = sanitizeText(stderr.trim()) || `exit ${signal || code}`;
      reject(new Error(`preview exited: ${detail}`));
    });
  });
  failure.catch(() => { /* handled через Promise.race или после успешного smoke */ });
  return { child, failure };
}

// Каждый HTTP-запрос ограничен по времени: зависший fetch не должен держать
// smoke бесконечно (и не должен игнорировать общий сигнал отмены preview).
const FETCH_TIMEOUT_MS = 10000;

async function fetchWithTimeout(url, options = {}) {
  const { timeoutMs = FETCH_TIMEOUT_MS, signal, ...init } = options;
  const controller = new AbortController();
  const onAbort = () => controller.abort(signal.reason || new Error("request aborted"));
  if (signal) {
    if (signal.aborted) controller.abort(signal.reason || new Error("request aborted"));
    else signal.addEventListener("abort", onAbort, { once: true });
  }
  const timer = setTimeout(() => {
    controller.abort(new Error(`request timed out after ${timeoutMs}ms`));
  }, timeoutMs);
  try {
    return await fetch(url, { ...init, signal: controller.signal });
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener("abort", onAbort);
  }
}

async function waitHttp(url, timeoutMs = 30000, signal) {
  const deadline = Date.now() + timeoutMs;
  let last = "not requested";
  while (Date.now() < deadline) {
    if (signal && signal.aborted) throw new Error("preview stopped before HTTP readiness");
    try {
      const remaining = Math.max(1, deadline - Date.now());
      const response = await fetchWithTimeout(url, {
        redirect: "follow",
        timeoutMs: Math.min(FETCH_TIMEOUT_MS, remaining),
        signal,
      });
      if (response.status === 200) return response;
      last = `HTTP ${response.status}`;
    } catch (error) {
      last = String(error);
    }
    if (signal && signal.aborted) throw new Error("preview stopped before HTTP readiness");
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error(`production preview did not become ready: ${last}`);
}

function validateHtml(html) {
  if (html.includes("/src/main.tsx")) {
    throw new Error("source-only /src/main.tsx found in production HTML; Vite dist was not deployed");
  }
  const urls = [];
  for (const match of html.matchAll(/<script[^>]+src=["']([^"']+)["']/g)) urls.push(match[1]);
  for (const match of html.matchAll(/<link[^>]+href=["']([^"']+\.css)["']/g)) urls.push(match[1]);
  if (!urls.length) throw new Error("no built JS/CSS assets in production HTML");
  return urls;
}

async function checkHtmlAssets(baseUrl, options = {}) {
  const { timeoutMs = FETCH_TIMEOUT_MS } = options;
  const response = await fetchWithTimeout(baseUrl, { redirect: "follow", timeoutMs });
  if (response.status !== 200) throw new Error(`production HTML HTTP ${response.status}`);
  const html = await response.text();
  const urls = validateHtml(html);
  for (const asset of urls) {
    const url = new URL(asset, baseUrl);
    if (url.origin !== new URL(baseUrl).origin) continue;
    const assetResponse = await fetchWithTimeout(url, { timeoutMs });
    if (assetResponse.status !== 200) throw new Error(`asset ${url} HTTP ${assetResponse.status}`);
    const contentType = String(assetResponse.headers.get("content-type") || "");
    if (asset.endsWith(".css") && !contentType.includes("text/css")) {
      throw new Error(`asset ${url} has invalid CSS MIME ${contentType}`);
    }
    if (asset.endsWith(".js") && !/javascript|ecmascript/.test(contentType)) {
      throw new Error(`asset ${url} has invalid JS MIME ${contentType}`);
    }
  }
}

// Универсальные «страница действительно отрисовалась» признаки. Интерактив
// (input/button) — только один из вариантов: чат-приложение было частным
// случаем, а smoke-профиль переиспользуется всеми Vite targets.
const PERCEIVABLE = [
  "canvas", "img", "svg", "video",
  "textarea", "input", "button", "select",
  "[role='button']", "[contenteditable='true']",
].join(", ");

function isLoadingPlaceholder(text) {
  const normalized = String(text || "").trim();
  if (!normalized) return false;
  // Исторический маркер sandbox-чата.
  if (/loading\s+(?:ai\s+)?chat/i.test(normalized)) return true;
  // Застрявший на «Loading…» экран: весь видимый текст — заглушка.
  return /^(?:loading|загрузка)(?:\s+(?:ai\s+)?chat)?[\s.…!]*$/i.test(normalized);
}

async function waitForRendered(page, timeoutMs) {
  try {
    await page.waitForFunction(
      (selector) => {
        if ((document.body && document.body.innerText || "").trim()) return true;
        return Array.from(document.querySelectorAll(selector)).some((element) => {
          const style = getComputedStyle(element);
          const rect = element.getBoundingClientRect();
          return style.display !== "none"
            && style.visibility !== "hidden"
            && Number(style.opacity) !== 0
            && rect.width > 0
            && rect.height > 0;
        });
      },
      PERCEIVABLE,
      { timeout: timeoutMs },
    );
  } catch (error) {
    throw new Error(
      `app rendered no perceivable content in ${timeoutMs}ms (blank page?): ${error.message}`,
    );
  }
}

// ---------------------------------------------------------------------------
// Диагностика честная: фатальны только ошибки самой страницы (same-origin),
// плюс любой pageerror. Сторонние origin (api.github.com,
// raw.githubusercontent.com и т.п.) пишутся в warnings: их 403/404 не
// описывают дефект target-страницы, а их отсутствие/лимиты - среда runner'а.
// ---------------------------------------------------------------------------

function originOf(value) {
  try {
    return new URL(String(value)).origin;
  } catch (_) {
    return "";
  }
}

function classifyOrigin(value, baseOrigin) {
  const origin = originOf(value);
  // Пустой/невалидный URL не приписываем к чужому origin: fail closed
  // (такая ошибка остаётся фатальной), но в отчёте видно origin: unknown.
  if (!origin) return "unknown";
  return origin === baseOrigin ? "same-origin" : "cross-origin";
}

// Query string может содержать токен (?token=...): в артефакт пишем только
// origin+path - этого достаточно для диагностики и без секретов.
function sanitizeUrl(value) {
  const text = String(value || "");
  try {
    const parsed = new URL(text);
    return `${parsed.origin}${parsed.pathname}`;
  } catch (_) {
    // Невалидный URL: query/fragment/userinfo режем вручную.
    return text
      .split("?")[0]
      .split("#")[0]
      .replace(/^([a-z][a-z0-9+.-]*:\/\/)[^/@]*@/i, "$1");
  }
}

// Свободный текст (console message, pageerror) может содержать URL целиком,
// вместе с query-токеном: чистим каждую http(s)-подстроку как URL, а также
// относительные пути с query/fragment ("/app.js?token=..."), остальной текст
// не трогаем. Слэш внутри слова ("and/or?x") не считается началом пути.
const URL_IN_TEXT =
  /(?:https?:\/\/[^\s<>"'`]+|(?<![A-Za-z0-9_~-])(?:\.{1,2}\/|\/|[A-Za-z0-9._~-]+\.[A-Za-z0-9]+)[^\s<>"'`]*[?#][^\s<>"'`]*)/gi;
// Хвостовая пунктуация обычно относится к тексту, а не к URL: "(см. https://x/y).".
const TRAILING_PUNCTUATION = /[)\]}>.,;:!?]+$/;

function sanitizeText(value) {
  return String(value || "").replace(URL_IN_TEXT, (match) => {
    const trailing = TRAILING_PUNCTUATION.exec(match);
    const tail = trailing ? trailing[0] : "";
    const url = tail ? match.slice(0, -tail.length) : match;
    return sanitizeUrl(url) + tail;
  });
}

// Event bus storage в fah-core ещё не опубликован (fah-core #299), а консоль
// по контракту трактует 404 как пустую шину. Явный allowlist: same-origin 404
// ровно на data-файлы шины - ожидаемое пустое состояние (warning), не дефект.
// Всё остальное same-origin >=400 остаётся фатальным.
const EXPECTED_EMPTY_PATHS = [/\/data\/events\.jsonl$/, /\/data\/modules\.json$/];

function isExpectedEmptyResponse(url, status, baseOrigin) {
  if (Number(status) !== 404) return false;
  if (classifyOrigin(url, baseOrigin) !== "same-origin") return false;
  let pathname = String(url);
  try {
    pathname = new URL(url).pathname;
  } catch (_) { /* оставляем как есть */ }
  return EXPECTED_EMPTY_PATHS.some((pattern) => pattern.test(pathname));
}

function createDiagnostics() {
  return { console: [], pageerror: [], requestFailed: [], http: [] };
}

function countBy(items, keyOf) {
  const counts = new Map();
  for (const item of items) {
    const key = keyOf(item);
    const previous = counts.get(key);
    if (previous) previous.count += 1;
    else counts.set(key, { ...item, count: 1 });
  }
  return [...counts.values()];
}

function attachDiagnostics(page, raw) {
  page.on("console", (message) => {
    if (message.type() !== "error") return;
    const location = message.location() || {};
    raw.console.push({ text: sanitizeText(message.text()), url: sanitizeUrl(location.url || "") });
  });
  page.on("pageerror", (error) => {
    raw.pageerror.push(sanitizeText(String(error)));
  });
  page.on("requestfailed", (request) => {
    raw.requestFailed.push({
      method: request.method(),
      url: sanitizeUrl(request.url()),
      error: (request.failure() && request.failure().errorText) || "failed",
    });
  });
  page.on("response", (response) => {
    if (response.status() >= 400) {
      raw.http.push({ status: response.status(), url: sanitizeUrl(response.url()) });
    }
  });
}

// Окно оседания: без него часть запросов ещё в полёте на момент скриншота, и
// диагностика видит только первую половину (гонка из fah-console#44).
function trackNetwork(page) {
  const pending = new Set();
  let lastActivity = Date.now();
  const touch = () => {
    lastActivity = Date.now();
  };
  page.on("request", (request) => {
    pending.add(request);
    touch();
  });
  const finished = (request) => {
    pending.delete(request);
    touch();
  };
  page.on("requestfinished", finished);
  page.on("requestfailed", finished);
  return {
    async settle({ quietMs = 500, timeoutMs = 10000 } = {}) {
      const started = Date.now();
      while (Date.now() - started < timeoutMs) {
        if (!pending.size && Date.now() - lastActivity >= quietMs) {
          return { settled: true, waitedMs: Date.now() - started, timeoutMs };
        }
        await new Promise((resolve) => setTimeout(resolve, 50));
      }
      // Таймаут - не ошибка: страница может легитимно держать соединение
      // (long-poll). Фиксируем в отчёте и идём дальше с тем, что успели.
      return {
        settled: false,
        waitedMs: Date.now() - started,
        timeoutMs,
        pending: [...pending].slice(0, 20).map((request) => sanitizeUrl(request.url())),
      };
    },
  };
}

function buildReport(raw, baseUrl) {
  const baseOrigin = originOf(baseUrl);
  // Санируем на границе артефакта: URL может прийти из любого источника.
  const rawHttp = raw.http.map((item) => ({ status: item.status, url: sanitizeUrl(item.url) }));
  const rawConsole = raw.console.map((item) => ({
    text: sanitizeText(item.text),
    url: sanitizeUrl(item.url),
  }));
  const rawRequestFailed = raw.requestFailed.map((item) => ({
    method: item.method,
    url: sanitizeUrl(item.url),
    error: sanitizeText(item.error),
  }));
  const http = countBy(rawHttp, (item) => `${item.status} ${item.url}`).map((item) => ({
    ...item,
    origin: classifyOrigin(item.url, baseOrigin),
  }));
  // Chromium дублирует каждый сетевой отказ в console («Failed to load
  // resource: ...»), но response/requestfailed дают URL и статус точнее.
  // Поэтому такие console-сообщения не считаем второй раз; повторяющиеся
  // прочие console-errors дедуплицируются по (text, url) с count.
  let suppressedConsoleErrors = 0;
  const consoleEntries = [];
  for (const entry of countBy(rawConsole, (item) => `${item.url}\n${item.text}`)) {
    if (/^Failed to load resource/i.test(entry.text)) {
      suppressedConsoleErrors += entry.count;
      continue;
    }
    consoleEntries.push({ ...entry, origin: classifyOrigin(entry.url, baseOrigin) });
  }
  const requestFailed = countBy(
    rawRequestFailed,
    (item) => `${item.method} ${item.url} ${item.error}`,
  ).map((item) => ({ ...item, origin: classifyOrigin(item.url, baseOrigin) }));

  const errors = { console: [], pageerror: [], requestFailed: [], http: [] };
  const warnings = { console: [], requestFailed: [], http: [] };
  // unknown origin трактуем как same-origin: лучше упасть на непонятном, чем
  // молча скрыть реальную ошибку страницы.
  const fatal = (origin) => origin !== "cross-origin";

  for (const entry of consoleEntries) {
    (fatal(entry.origin) ? errors.console : warnings.console).push(entry);
  }
  // pageerror - исключение в JS страницы: фатально всегда, без origin-фильтра.
  for (const text of raw.pageerror) errors.pageerror.push({ text: sanitizeText(text) });
  for (const entry of requestFailed) {
    (fatal(entry.origin) ? errors.requestFailed : warnings.requestFailed).push(entry);
  }
  for (const entry of http) {
    const expectedEmpty = isExpectedEmptyResponse(entry.url, entry.status, baseOrigin);
    if (fatal(entry.origin) && !expectedEmpty) {
      errors.http.push(entry);
    } else if (expectedEmpty) {
      warnings.http.push({
        ...entry,
        expectedEmpty: true,
        reason: "event bus storage not published yet (fah-core #299); 404 means empty bus",
      });
    } else {
      warnings.http.push(entry);
    }
  }
  const count = (groups) => Object.values(groups).reduce((sum, items) => sum + items.length, 0);
  return {
    baseUrl: sanitizeUrl(baseUrl),
    errors,
    warnings,
    summary: {
      errorCount: count(errors),
      warningCount: count(warnings),
      suppressedConsoleErrors,
    },
  };
}

function errorSummary(errors) {
  return [
    errors.pageerror.length ? `${errors.pageerror.length} page error(s)` : "",
    errors.console.length ? `${errors.console.length} console error(s)` : "",
    errors.requestFailed.length ? `${errors.requestFailed.length} failed request(s)` : "",
    errors.http.length ? `${errors.http.length} HTTP error(s)` : "",
  ].filter(Boolean).join(", ");
}

async function browserSmoke(baseUrl, outputPrefix) {
  const options = args();
  const { chromium } = require(path.join(options.workdir, "node_modules", "@playwright", "test"));
  const browser = await chromium.launch({ headless: true, args: ["--no-sandbox"] });
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  const raw = createDiagnostics();
  attachDiagnostics(page, raw);
  const network = trackNetwork(page);
  let networkInfo = { settled: null, waitedMs: 0, timeoutMs: options.settleTimeout };
  let report;
  try {
    await page.goto(baseUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
    await waitForRendered(page, options.renderTimeout);
    networkInfo = await network.settle({ timeoutMs: options.settleTimeout });
    const bodyText = (await page.locator("body").innerText().catch(() => "")).trim();
    if (isLoadingPlaceholder(bodyText)) {
      throw new Error(`Loading placeholder remained after browser startup: ${bodyText.slice(0, 200)}`);
    }
    await page.screenshot({ path: path.join(artifactsDir(), `${outputPrefix}.png`), fullPage: true });
  } finally {
    // Артефакт сохраняется всегда - и при падении, и при успехе.
    try {
      report = buildReport(raw, baseUrl);
      report.network = networkInfo;
      saveDiagnostics(`${outputPrefix}.json`, report);
    } finally {
      await browser.close();
    }
  }
  const details = errorSummary(report.errors);
  if (details) {
    throw new Error(`browser smoke found same-origin errors: ${details}; see ${outputPrefix}.json`);
  }
}

async function main() {
  const options = args();
  if (options.htmlFile) {
    validateHtml(fs.readFileSync(options.htmlFile, "utf8"));
    console.log(`production HTML static check passed: ${options.htmlFile}`);
    return;
  }
  let preview;
  let previewFailure;
  try {
    const baseUrl = options.liveUrl || `http://127.0.0.1:4173${options.basePath}`;
    const waitAbort = new AbortController();
    if (!options.liveUrl) {
      const started = startPreview(options.workdir);
      preview = started.child;
      previewFailure = started.failure;
      // Отменяем HTTP-ожидание сразу: иначе его таймеры держат процесс ещё
      // 30 секунд после уже понятной ошибки preview.
      previewFailure.catch(() => waitAbort.abort());
    }
    const ready = waitHttp(baseUrl, 30000, waitAbort.signal);
    ready.catch(() => { /* отказ уже вернул Promise.race */ });
    await (previewFailure ? Promise.race([ready, previewFailure]) : ready);
    await checkHtmlAssets(baseUrl);
    await browserSmoke(baseUrl, options.liveUrl ? "live-smoke" : "production-smoke");
    console.log(`production browser smoke passed: ${baseUrl}`);
  } catch (error) {
    saveDiagnostics("production-smoke-error.json", {
      error: sanitizeText(String(error)),
      stack: sanitizeText(error.stack || ""),
    });
    throw error;
  } finally {
    if (preview && preview.pid) {
      try { process.kill(-preview.pid, "SIGTERM"); } catch (_) { /* already stopped */ }
    }
  }
}

if (require.main === module) {
  main().catch((error) => {
    // Терминальный вывод уходит в лог CI: чистим URL-токены из стека,
    // как это уже делает diagnostics-путь в main().
    console.error(sanitizeText(error.stack || String(error)));
    process.exitCode = 1;
  });
}

module.exports = {
  isLoadingPlaceholder,
  validateHtml,
  waitForRendered,
  previewCommand,
  startPreview,
  sanitizeUrl,
  sanitizeText,
  classifyOrigin,
  isExpectedEmptyResponse,
  createDiagnostics,
  countBy,
  buildReport,
  fetchWithTimeout,
  waitHttp,
  checkHtmlAssets,
};
