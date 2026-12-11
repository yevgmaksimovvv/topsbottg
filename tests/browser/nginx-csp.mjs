import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { tmpdir } from "node:os";
import { resolve } from "node:path";
import { test } from "node:test";
import { chromium } from "playwright";

test("Mini App modules, styles, blob media and native SSE under Nginx CSP", async () => {
  const base = process.env.NGINX_BASE_URL || "http://127.0.0.1:18081";
  const evidence = process.env.BROWSER_EVIDENCE_DIR || resolve(tmpdir(), "topsbottg-nginx-evidence");
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    page.setDefaultTimeout(12000);
    const errors = [];
    const unexpected = [];
    const attachments = new Map();
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("response", (response) => {
      if (response.url().includes("/api/admin/chat-messages/") && response.url().endsWith("/attachment"))
        attachments.set(response.url(), response);
      if (response.url().startsWith(base + "/api/") && response.status() >= 400)
        unexpected.push(response.url() + ": " + response.status());
    });
    await page.addInitScript(() => {
      window.Telegram = { WebApp: {
        initData: "test-admin", colorScheme: "light", themeParams: {},
        viewportHeight: innerHeight, ready() {}, expand() {}, onEvent() {},
        BackButton: { onClick() {}, offClick() {}, show() {}, hide() {} },
      } };
      window.__cspViolations = [];
      document.addEventListener("securitypolicyviolation", (event) => {
        window.__cspViolations.push(event.violatedDirective + ": " + event.blockedURI);
      });
      // Observe the actual native EventSource without replacing its network behavior.
      window.__sseFrames = [];
      const NativeEventSource = window.EventSource;
      window.EventSource = class extends NativeEventSource {
        constructor(...args) {
          super(...args);
          this.addEventListener("ping", (event) => window.__sseFrames.push(event.data));
        }
      };
    });
    await page.route("https://telegram.org/**", (route) =>
      route.fulfill({ contentType: "application/javascript", body: "" }));
    const response = await page.goto(base + "/miniapp/");
    assert.ok(response?.ok());
    assert.match(response.headers()["content-security-policy"], /media-src 'self' blob:/);
    await page.locator("#inbox-open").waitFor({ state: "visible" });
    assert.equal(await page.locator(".bottom-nav").evaluate((node) =>
      getComputedStyle(node).display), "grid");
    await page.waitForFunction(() => window.__sseFrames.includes("{}"));
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Test recipient").click();
    const photo = page.locator('[data-inbox-photo="203"]');
    await photo.scrollIntoViewIfNeeded();
    await page.waitForFunction(() => {
      const image = document.querySelector('[data-inbox-photo="203"]');
      return image?.src.startsWith("blob:") && image.complete && image.naturalWidth === 1;
    });
    await page.locator('[data-inbox-load-voice="205"]').click();
    await page.waitForFunction(() => {
      const audio = document.querySelector('[data-inbox-audio-player="205"]');
      return audio?.src.startsWith("blob:") && audio.readyState >= 1 && audio.duration > 0;
    });
    await page.locator('[data-inbox-audio-player="205"]').evaluate(async (audio) => {
      await audio.play();
      audio.pause();
    });
    for (const id of [203, 205]) {
      const attachment = attachments.get(base + "/api/admin/chat-messages/" + id + "/attachment");
      assert.ok(attachment?.ok());
      const headers = await attachment.headersArray();
      const values = (name) => headers.filter((header) => header.name.toLowerCase() === name)
        .map((header) => header.value);
      assert.deepEqual(values("cache-control"), ["no-store"]);
      assert.deepEqual(values("x-content-type-options"), ["nosniff"]);
      assert.deepEqual(values("referrer-policy"), ["no-referrer"]);
      // Keep the upstream attachment sandbox in addition to the common policy.
      assert.ok(values("content-security-policy").some((value) => value.includes("sandbox")));
    }
    assert.deepEqual(await page.evaluate(() => window.__cspViolations), []);
    assert.deepEqual(errors, []);
    assert.deepEqual(unexpected, []);
    await mkdir(evidence, { recursive: true });
    await page.screenshot({ path: resolve(evidence, "nginx-csp-inbox.png") });
  } finally {
    await browser.close();
  }
});
