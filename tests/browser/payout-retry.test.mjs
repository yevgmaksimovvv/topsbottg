import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { extname, resolve } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const baseline = process.env.PAYOUT_RETRY_BASELINE_FRONTEND;
const frontend = baseline || fileURLToPath(new URL("../../frontend/", import.meta.url));
const evidence = process.env.BROWSER_EVIDENCE_DIR;
const mime = { ".html": "text/html", ".css": "text/css", ".js": "text/javascript" };
const payout = { id: 72, status: "partially_failed", workflow_state: "delivery_errors", period_label: "01.03–14.03" };

for (const width of [320, 390, 768, 1280]) {
  for (const theme of ["light", "dark"]) {
    test(`addressed payout retry at ${width}px ${theme}`, { timeout: 15_000 }, async () => {
      const browser = await chromium.launch();
      try {
        const page = await browser.newPage({ viewport: { width, height: 820 } });
        page.setDefaultTimeout(5000);
        const errors = [];
        await page.clock.install({ time: new Date("2026-12-19T14:59:00Z") });
        page.on("pageerror", (error) => errors.push(error.message));
        await page.addInitScript((colorScheme) => {
          window.Telegram = {
            WebApp: { initData: "test-admin", colorScheme, themeParams: {}, ready() {}, expand() {}, onEvent() {} },
          };
          window.EventSource = class extends EventTarget { close() {} };
        }, theme);
        await page.route("https://telegram.org/**", (route) => route.abort());
        await page.route("http://payout.test/miniapp/**", (route) => {
          const file = new URL(route.request().url()).pathname.slice("/miniapp/".length) || "index.html";
          return route.fulfill({ path: resolve(frontend, file), contentType: mime[extname(file)] });
        });
        const failed = { status: "failed", delivery_retry_count: 0 };
        const target = { ...failed, id: 501, user_id: 51, full_name: "Анна Тестовая", failure_code: "local_error" };
        const unknown = { ...failed, id: 502, user_id: 52, full_name: "Иван Тестовый", failure_code: "outcome_unknown" };
        const waiting = {
          ...failed, id: 503, user_id: 53, full_name: "Ольга Тестовая", failure_code: "rate_limited",
          retry_not_before: "2026-12-19T15:00:00Z",
        };
        const recipients = [target, unknown, waiting];
        const started = Promise.withResolvers();
        const release = Promise.withResolvers();
        const posts = [];
        let reads = 0;
        let retryError = null;
        await page.route("**/api/**", async (route) => {
          const path = new URL(route.request().url()).pathname;
          if (path.endsWith("/retry-delivery")) {
            posts.push({ path, data: route.request().postDataJSON() });
            if (retryError) return route.fulfill(retryError);
            started.resolve();
            await release.promise;
            // The server accepted the repeat, and the next attempt has already failed.
            Object.assign(target, { delivery_retry_count: 1, failure_code: "rejected" });
            return route.abort();
          }
          if (path === "/api/admin/payouts/72") reads++;
          const responses = {
            "/api/admin/admin-directory": [], "/api/admin/admin-invitations": [],
            "/api/admin/me": { telegram_user_id: 123, role: "owner", is_admin: true },
            "/api/admin/events-token": { expires_in: 300 },
            "/api/admin/study-groups": [],
            "/api/admin/users": { items: [], offset: 0, has_more: false },
            "/api/admin/conversations/summary": { unread_count: 0 },
            "/api/admin/payouts": [payout],
            "/api/admin/payouts/72": { payout, recipients },
          };
          assert.ok(Object.hasOwn(responses, path), `Unexpected API route: ${path}`);
          return route.fulfill({ json: responses[path] });
        });

        await page.goto("http://payout.test/miniapp/");
        await page.locator('[data-mobile-view="payouts"]').click();
        await page.locator('button[data-payout-id="72"]').click();
        await page.locator('[data-mobile-view="recipients"]').click();
        for (const recipient of recipients) {
          const summary = page.locator(`[data-expand-recipient="${recipient.id}"]`);
          await summary.waitFor();
          if (await summary.getAttribute("aria-expanded") === "false") await summary.click();
        }
        const targetRow = page.locator('[data-recipient-row="501"]');
        const capture = async (label) => {
          if (!evidence) return;
          await mkdir(evidence, { recursive: true });
          await page.screenshot({ path: resolve(evidence, `${label}-${theme}-${width}.png`) });
        };
        await targetRow.scrollIntoViewIfNeeded();
        await capture(baseline ? "before" : "after");
        if (baseline) return;
        const retry = targetRow.getByRole("button", { name: "Повторить отправку уведомления", exact: true });
        assert.equal(await page.locator('[data-action="retry-recipient"]').count(), 1);
        assert.match(await page.locator('[data-recipient-row="502"]').innerText(), /Проверьте Telegram/);
        assert.match(await page.locator('[data-recipient-row="503"]').innerText(), /Повтор возможен/);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);

        await retry.click();
        const dialog = page.getByRole("dialog");
        await dialog.waitFor();
        await dialog.getByRole("heading", {
          name: "Повторить отправку уведомления в Telegram?",
          exact: true,
        }).waitFor();
        const confirm = dialog.getByRole("button", { name: "Повторить отправку уведомления", exact: true });
        await confirm.waitFor();
        const buttonsFit = await dialog.evaluate((node) => {
          const bounds = node.getBoundingClientRect();
          return node.scrollWidth <= node.clientWidth && [...node.querySelectorAll(".dialog-actions button")]
            .every((button) => {
              const box = button.getBoundingClientRect();
              return box.left >= bounds.left && box.right <= bounds.right &&
                button.scrollWidth <= button.clientWidth;
            });
        });
        assert.equal(buttonsFit, true);
        assert.match(await dialog.innerText(), /Анна Тестовая · #51/);
        assert.match(await dialog.innerText(), /Выплата #72 · 01.03–14.03/);
        await capture("confirm");
        await page.keyboard.press("Escape");
        await dialog.waitFor({ state: "hidden" });
        assert.deepEqual(posts, []);

        if (width === 390 && theme === "dark") {
          await retry.evaluate((button) => {
            const dialog = document.querySelector("#confirm-dialog");
            button.click();
            dialog.close("cancel");
            dialog.addEventListener("close", () => { dialog.dataset.staleCloseSeen = "true"; }, { once: true });
            button.click();
          });
          await page.waitForFunction(() => document.querySelector("#confirm-dialog").dataset.staleCloseSeen);
          assert.equal(await dialog.isVisible(), true);
        } else {
          await retry.click();
        }
        try {
          await confirm.evaluate((button) => { button.click(); button.click(); });
          await started.promise;
          assert.equal(await confirm.isDisabled(), true);
          const box = await dialog.boundingBox();
          assert.ok(box.x >= 0 && box.x + box.width <= width + 1);
          assert.deepEqual(posts, [{ path: "/api/admin/payouts/72/recipients/501/retry-delivery", data: { expected_retry_count: 0 } }]);
          const readsBefore = reads;
          release.resolve();
          await dialog.waitFor({ state: "hidden" });
          await targetRow.getByText("Повторов доставки: 1", { exact: true }).waitFor();
          await targetRow.getByText("Telegram отклонил сообщение. Повтор недоступен.").waitFor();
          assert.ok(reads > readsBefore);
          assert.equal(posts.length, 1);
          assert.equal(await retry.count(), 0);
          await page.waitForFunction(() => document.activeElement?.dataset.expandRecipient === "501");
          assert.deepEqual(errors, []);
          await capture("reconciled");
          if (width === 390 && theme === "dark") {
            const waitingRow = page.locator('[data-recipient-row="503"]');
            const retryAfterPause = waitingRow.getByRole("button", { name: "Повторить отправку уведомления", exact: true });
            assert.equal(await retryAfterPause.count(), 0);
            await page.clock.fastForward(61_000);
            await retryAfterPause.waitFor();
            for (const [detail, message] of [
              ["Telegram временно ограничил отправку. Повтор пока недоступен.", /Telegram временно ограничил отправку/],
              ["synthetic internal details", /Данные выплаты изменились/],
            ]) {
              retryError = { status: 409, json: { detail } };
              await retryAfterPause.click();
              await confirm.click();
              await dialog.waitFor({ state: "hidden" });
              await page.locator("#toast").getByText(message).waitFor();
              assert.doesNotMatch(await page.locator("#toast").innerText(), /synthetic internal details/);
            }
            retryError = { status: 404, json: { detail: "Not Found" } };
            const readsBeforeRollback = reads;
            await retryAfterPause.click();
            await confirm.click();
            await dialog.waitFor({ state: "hidden" });
            assert.deepEqual(posts.at(-1), {
              path: "/api/admin/payouts/72/recipients/503/retry-delivery",
              data: { expected_retry_count: 0 },
            });
            assert.equal(posts.length, 4);
            assert.ok(reads > readsBeforeRollback);
            assert.match(await waitingRow.innerText(), /Повторов доставки: 0/);
            await page.getByText("Повтор доставки недоступен. Проверьте выплату.", { exact: true }).waitFor();
          }
        } finally {
          release.resolve();
        }
      } finally {
        await browser.close();
      }
    });
  }
}
