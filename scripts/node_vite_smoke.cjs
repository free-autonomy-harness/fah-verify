#!/usr/bin/env node
/* Trusted production-preview smoke; зависимости берутся только из target. */
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");

function args() {
  const result = { workdir: "", basePath: "", liveUrl: "", htmlFile: "", renderTimeout: 20000 };
  for (let i = 2; i < process.argv.length; i += 2) {
    const key = process.argv[i];
    const value = process.argv[i + 1];
    if (key === "--workdir") result.workdir = value;
    if (key === "--base-path") result.basePath = value;
    if (key === "--live-url") result.liveUrl = value;
    if (key === "--html-file") result.htmlFile = value;
    if (key === "--render-timeout") result.renderTimeout = Number(value) || 20000;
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

async function waitHttp(url, timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  let last = "not requested";
  while (Date.now() < deadline) {
    try {
      const response = await fetch(url, { redirect: "follow" });
      if (response.status === 200) return response;
      last = `HTTP ${response.status}`;
    } catch (error) {
      last = String(error);
    }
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

async function checkHtmlAssets(baseUrl) {
  const response = await fetch(baseUrl, { redirect: "follow" });
  if (response.status !== 200) throw new Error(`production HTML HTTP ${response.status}`);
  const html = await response.text();
  const urls = validateHtml(html);
  for (const asset of urls) {
    const url = new URL(asset, baseUrl);
    if (url.origin !== new URL(baseUrl).origin) continue;
    const assetResponse = await fetch(url);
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

async function browserSmoke(baseUrl, outputPrefix) {
  const options = args();
  const { chromium } = require(path.join(options.workdir, "node_modules", "@playwright", "test"));
  const browser = await chromium.launch({ headless: true, args: ["--no-sandbox"] });
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  const diagnostics = { consoleErrors: [], pageErrors: [], requestFailed: [], httpErrors: [] };
  page.on("console", (message) => {
    if (message.type() === "error") diagnostics.consoleErrors.push(message.text());
  });
  page.on("pageerror", (error) => diagnostics.pageErrors.push(String(error)));
  page.on("requestfailed", (request) => {
    diagnostics.requestFailed.push(`${request.method()} ${request.url()}: ${request.failure()?.errorText || "failed"}`);
  });
  page.on("response", (response) => {
    if (response.status() >= 400) diagnostics.httpErrors.push(`${response.status()} ${response.url()}`);
  });
  try {
    await page.goto(baseUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
    await waitForRendered(page, options.renderTimeout);
    const bodyText = (await page.locator("body").innerText().catch(() => "")).trim();
    if (isLoadingPlaceholder(bodyText)) {
      throw new Error(`Loading placeholder remained after browser startup: ${bodyText.slice(0, 200)}`);
    }
    await page.screenshot({ path: path.join(artifactsDir(), `${outputPrefix}.png`), fullPage: true });
    const failed = Object.values(diagnostics).some((items) => items.length);
    saveDiagnostics(`${outputPrefix}.json`, diagnostics);
    if (failed) throw new Error("browser console/network errors found; see diagnostics artifact");
  } finally {
    await browser.close();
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
  try {
    const baseUrl = options.liveUrl || `http://127.0.0.1:4173${options.basePath}`;
    if (!options.liveUrl) {
      const env = {
        PATH: process.env.PATH || "/usr/bin:/bin",
        HOME: process.env.HOME || "/tmp",
        LANG: process.env.LANG || "C.UTF-8",
        CI: "1",
      };
      preview = spawn("npm", ["run", "preview", "--", "--host", "127.0.0.1", "--port", "4173"], {
        cwd: options.workdir,
        env,
        detached: true,
        stdio: "ignore",
      });
    }
    await waitHttp(baseUrl);
    await checkHtmlAssets(baseUrl);
    await browserSmoke(baseUrl, options.liveUrl ? "live-smoke" : "production-smoke");
    console.log(`production browser smoke passed: ${baseUrl}`);
  } catch (error) {
    saveDiagnostics("production-smoke-error.json", { error: String(error), stack: error.stack || "" });
    throw error;
  } finally {
    if (preview && preview.pid) {
      try { process.kill(-preview.pid, "SIGTERM"); } catch (_) { /* already stopped */ }
    }
  }
}

if (require.main === module) {
  main().catch((error) => {
    console.error(error.stack || String(error));
    process.exitCode = 1;
  });
}

module.exports = { isLoadingPlaceholder, validateHtml, waitForRendered };
