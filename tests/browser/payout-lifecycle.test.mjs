import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { extname, resolve } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "playwright";

const frontend = fileURLToPath(new URL("../../frontend/", import.meta.url));
const evidence = process.env.BROWSER_EVIDENCE_DIR;
const mime = { ".html": "text/html", ".css": "text/css", ".js": "text/javascript" };
const period = "01.03 – 14.03";
const archiveLabel = "В архив";
const cancelLabel = "Отменить выплату";
const workflow = {
  draft: "draft", sending: "sending", sent: "awaiting_confirmation",
  partially_failed: "delivery_errors", completed: "closed", cancelled: "cancelled",
};

async function withHistory({ status = "partially_failed", width = 390, theme = "light", engine = chromium } = {}, scenario) {
  const browser = await engine.launch();
  try {
    const page = await browser.newPage({ viewport: { width, height: 740 } });
    page.setDefaultTimeout(5000);
    const errors = [];
    const writes = [];
    const recipients = ["paid", "payment_received", "failed", "cancelled"].map((status, index) => ({
      id: index + 10, user_id: index + 40, status, full_name: `Тестовый получатель ${index + 1}`,
      ...(status === "payment_received" ? {
        payment_snapshot_version: 1,
        payment_profile_snapshot: { raw_payment_details: "Банк Пример · +79000000011" },
      } : {}),
    }));
    const payout = { id: 72, period_label: period, paid_recipient_count: 1, active_recipient_count: 3, cancelled_recipient_count: 1 };
    const changeStatus = (next) => Object.assign(payout, { status: next, workflow_state: workflow[next] });
    changeStatus(status);
    const second = { id: 73, period_label: "15.03 – 31.03", status: "sent", workflow_state: workflow.sent };
    let responder;
    page.on("pageerror", (error) => errors.push(error.message));
    await page.addInitScript((colorScheme) => {
      window.Telegram = {
        WebApp: { initData: "test-admin", colorScheme, themeParams: {}, ready() {}, expand() {},
        onEvent(name, callback) { if (name === "activated") window.activateMiniApp = callback; } },
      };
      window.EventSource = class extends EventTarget {
        static CLOSED = 2;
        constructor() { super(); window.testEvents = this; }
        close() {}
      };
    }, theme);
    await page.route("https://telegram.org/**", (route) => route.abort());
    const scripts = [];
    await page.route("http://payout.test/miniapp/**", (route) => {
      const file = new URL(route.request().url()).pathname.slice("/miniapp/".length) || "index.html";
      if (file.endsWith(".js")) scripts.push(file);
      return route.fulfill({ path: resolve(frontend, file), contentType: mime[extname(file)] });
    });
    await page.route("**/api/**", async (route) => {
      const request = route.request();
      const { pathname } = new URL(request.url());
      if (request.method() === "POST" && pathname.startsWith("/api/admin/payouts/")) {
        writes.push({ path: pathname, body: request.postDataJSON() });
        return responder(route);
      }
      const responses = {
        "/api/admin/me": { telegram_user_id: 123, role: "admin", is_admin: true },
        "/api/admin/events-token": { expires_in: 300 },
        "/api/admin/study-groups": [],
        "/api/admin/users": { items: [], offset: 0, has_more: false },
        "/api/admin/conversations/summary": { unread_count: 0 },
        "/api/admin/payouts": [payout, second],
        "/api/admin/payouts/72": { payout, recipients },
        "/api/admin/payouts/73": { payout: second, recipients: [] },
      };
      assert.ok(Object.hasOwn(responses, pathname), `Unexpected API route: ${pathname}`);
      return route.fulfill({ json: responses[pathname] });
    });
    await page.goto("http://payout.test/miniapp/");
    await page.locator('[data-mobile-view="payouts"]').click();
    const row = page.locator('button[data-payout-id="72"]');
    const otherRow = page.locator('button[data-payout-id="73"]');
    const details = page.locator('[data-payout-history-menu="72"]');
    const more = details.locator("summary");
    const dialog = page.locator("#confirm-dialog");
    await row.click();
    await page.locator("#history-current-context").getByText(/Текущая: #72/).waitFor();
    const open = async (label) => {
      await more.click();
      await details.getByRole("button", { name: label, exact: true }).click();
      await dialog.waitFor();
    };
    const delayWrite = () => {
      const entered = Promise.withResolvers();
      responder = async (route) => {
        const answer = Promise.withResolvers();
        entered.resolve(answer.resolve);
        const options = await answer.promise;
        return route.fulfill(options);
      };
      return entered.promise;
    };
    const emitPayoutChanged = () => page.evaluate(() => {
      window.testEvents.dispatchEvent(new MessageEvent("payout_changed", { data: '{"payout_id":72}' }));
    });
    await scenario({
      page, row, otherRow, details, more, dialog, open, writes, changeStatus, payout, delayWrite,
      emitPayoutChanged, recipients, scripts,
    });
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
}

async function capture(page, name) {
  if (!evidence) return;
  await mkdir(evidence, { recursive: true });
  await page.screenshot({ path: resolve(evidence, `${name}.png`) });
}

async function assertFits(page, element, width) {
  const box = await element.boundingBox();
  assert.ok(box.x >= 0 && box.x + box.width <= width + 1, JSON.stringify(box));
  assert.ok(box.y >= 0 && box.y + box.height <= 741, JSON.stringify(box));
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
}

for (const width of [320, 390, 768, 1280]) {
  for (const [engineName, engine] of Object.entries({ chromium, webkit })) {
    for (const theme of ["light", "dark"]) {
      test(`archive and cancel fit ${width}px ${theme} ${engineName}`, async () => {
        await withHistory({ width, theme, engine }, async ({ page, details, more, dialog, open, writes }) => {
          await more.click();
          await assertFits(page, details.locator(".history-payout-menu-content"), width);
          assert.deepEqual(await details.getByRole("button").allTextContents(), [archiveLabel, cancelLabel]);
          await capture(page, `after-menu-${theme}-${width}-${engineName}`);
          await page.keyboard.press("Escape");
          for (const [label, operation, warning] of [
            [archiveLabel, "archive", "Неоплаченные получатели останутся неоплаченными."],
            [cancelLabel, "cancel", "Отправленные сообщения останутся в Telegram."],
          ]) {
            await open(label);
            assert.match(await dialog.innerText(), /Выплата #72 · 01\.03 – 14\.03/);
            assert.match(await dialog.innerText(), /Незавершённых получателей: 2/);
            assert.ok((await dialog.innerText()).includes(warning));
            const back = dialog.getByRole("button", { name: "Назад" });
            assert.equal(await back.evaluate((node) => node === document.activeElement), true);
            await assertFits(page, dialog, width);
            await capture(page, `after-${operation}-${theme}-${width}-${engineName}`);
            await back.click();
            await dialog.waitFor({ state: "hidden" });
            assert.equal(await more.evaluate((node) => node === document.activeElement), true);
          }
          assert.deepEqual(writes, []);
        });
      });
    }
  }
}

for (const [status, buttons] of [
  ["draft", [cancelLabel]], ["sending", [cancelLabel]],
  ["sent", [archiveLabel, cancelLabel]],
  ["completed", [archiveLabel]], ["cancelled", [archiveLabel]],
]) {
  test(`payout state ${status} only offers permitted actions`, async () => {
    await withHistory({ status }, async ({ details, more }) => {
      await more.click();
      assert.deepEqual(await details.getByRole("button").allTextContents(), buttons);
    });
  });
}

for (const [label, operation, status, result] of [
  [archiveLabel, "archive", "completed", "Закрыта"], [cancelLabel, "cancel", "cancelled", "Отменена"],
]) {
  test(`${operation} submits once and reconciles the selected payout, history and payment card`, async () => {
    await withHistory({}, async ({ page, row, more, dialog, open, writes, changeStatus, payout, delayWrite }) => {
      await open(label);
      const incoming = delayWrite();
      const button = dialog.getByRole("button", { name: label, exact: true });
      await button.dblclick();
      const respond = await incoming;
      assert.equal(await button.isDisabled(), true);
      await page.keyboard.press("Enter");
      await page.keyboard.press("Escape");
      assert.equal(await dialog.isVisible(), true);
      assert.deepEqual(writes, [{
        path: `/api/admin/payouts/72/lifecycle/${operation}`,
        body: { status: "partially_failed", period_label: period, unfinished_recipient_count: 2 },
      }]);
      changeStatus(status);
      if (operation === "archive") payout.archived_at = "2026-12-20T13:00:00Z";
      respond({ json: payout });
      await dialog.waitFor({ state: "hidden" });
      if (operation === "archive") {
        await page.locator(".payout-archive > summary").click();
        assert.equal(await page.locator(".payout-archive").locator(row).count(), 1);
      }
      await row.getByText(result, { exact: true }).waitFor();
      await page.locator("#history-current-context").getByText(new RegExp(`Текущая: #72.+${result}`)).waitFor();
      if (operation === "archive") {
        assert.equal(await more.count(), 0);
        await row.click();
      }
      await page.locator('[data-mobile-view="recipients"]').click();
      await page.locator("#recipients-context").getByText(new RegExp(`Текущая: #72.+${result}`)).waitFor();
      const badge = (id) => page.locator(`[data-recipient-row="${id}"] .badge`).innerText();
      assert.deepEqual(await Promise.all([10, 11, 12, 13].map(badge)),
        ["Выплачено", "Не оплачено", "Ошибка отправки", "Отменён"]);
      await page.locator('[data-expand-recipient="11"]').click();
      assert.equal(await page.locator('[data-copy-recipient="11"], [data-action="mark-paid"]').count(), 0);
      assert.match(await page.locator('[data-recipient-details="11"]').innerText(), /Банк Пример/);
    });
  });
}

for (const mode of ["selection", "realtime"]) {
  test(`payout confirmation rejects a stale ${mode} before sending`, async () => {
    await withHistory({}, async ({ page, otherRow, dialog, open, writes, changeStatus, emitPayoutChanged }) => {
      await open(archiveLabel);
      if (mode === "selection") {
        await otherRow.evaluate((button) => button.click());
        await page.locator("#history-current-context").getByText(/Текущая: #73/).waitFor();
      } else {
        changeStatus("sending");
        await emitPayoutChanged();
        await page.locator("#history-current-context").getByText(/Текущая: #72.+Рассылается/).waitFor();
      }
      await dialog.getByRole("button", { name: archiveLabel, exact: true }).click();
      await dialog.waitFor({ state: "hidden" });
      await page.locator("#toast").getByText(/Выплата изменилась/).waitFor();
      assert.deepEqual(writes, []);
    });
  });
}

for (const status of [403, 404, 409]) {
  test(`confirmed cancel handles ${status} without a fallback write`, async () => {
    await withHistory({}, async ({ page, row, dialog, open, writes, changeStatus, delayWrite }) => {
      await open(cancelLabel);
      const incoming = delayWrite();
      await dialog.getByRole("button", { name: cancelLabel, exact: true }).click();
      const respond = await incoming;
      if (status === 409) changeStatus("completed");
      respond({ status, json: { detail: status === 409 ? "payout_status_changed" : "Not Found" } });
      await dialog.waitFor({ state: "hidden" });
      if (status === 403) {
        await row.waitFor({ state: "detached" });
        await page.getByText("Недостаточно прав администратора. Проверьте доступ и откройте Mini App заново.",
          { exact: true }).waitFor();
      } else if (status === 404) {
        await page.getByText(/Действие недоступно/).waitFor();
        await row.getByText("Ошибки рассылки", { exact: true }).waitFor();
      } else {
        await page.getByText(/Выплата изменилась/).waitFor();
        await row.getByText("Закрыта", { exact: true }).waitFor();
      }
      assert.equal(writes.length, 1);
      assert.equal(writes[0].path, "/api/admin/payouts/72/lifecycle/cancel");
    });
  });
}

test("a late archive result updates history without replacing a different selected card", async () => {
  await withHistory({}, async ({ page, row, otherRow, dialog, open, writes, changeStatus, payout, delayWrite }) => {
    await open(archiveLabel);
    const incoming = delayWrite();
    await dialog.getByRole("button", { name: archiveLabel, exact: true }).click();
    const respond = await incoming;
    await otherRow.evaluate((button) => button.click());
    await page.locator("#history-current-context").getByText(/Текущая: #73/).waitFor();
    changeStatus("completed");
    payout.archived_at = "2026-12-20T13:00:00Z";
    respond({ json: payout });
    await dialog.waitFor({ state: "hidden" });
    await page.locator(".payout-archive > summary").click();
    await row.getByText("Закрыта", { exact: true }).waitFor();
    await page.locator("#history-current-context").getByText(/Текущая: #73/).waitFor();
    assert.equal(writes.length, 1);
  });
});

for (const [engineName, engine] of Object.entries({ chromium, webkit })) {
  test(`waiting and empty payment snapshots are safe in ${engineName}`, async () => {
    await withHistory({ engine, width: 320, theme: "dark" }, async ({ page, recipients, emitPayoutChanged }) => {
      Object.assign(recipients[1], { payment_snapshot_version: 0, payment_profile_snapshot: null });
      recipients.unshift(
        { id: 20, full_name: "Заполняет реквизиты", status: "payment_required" },
        { id: 21, full_name: "Подтверждает реквизиты", status: "sent" },
        { id: 22, full_name: "Ждёт отправки", status: "pending" },
        { id: 23, full_name: "Получает уведомление", status: "sending" },
      );
      await emitPayoutChanged();
      await page.locator('[data-mobile-view="recipients"]').click();
      await page.locator('[data-recipient-row="20"]').waitFor();
      await page.locator('[data-filter="problems"]').click();
      assert.deepEqual(await page.locator("[data-recipient-row]").evaluateAll((rows) =>
        rows.map((row) => row.dataset.recipientRow)), ["12"]);
      await page.locator('[data-filter="awaiting"]').click();
      assert.deepEqual(await page.locator("[data-recipient-row]").evaluateAll((rows) =>
        rows.map((row) => row.dataset.recipientRow)), ["20", "21"]);
      await page.locator('[data-expand-recipient="20"]').click();
      await page.getByText("Получатель ещё заполняет реквизиты.").waitFor();
      await page.locator('[data-filter="payable"]').click();
      await page.locator('[data-expand-recipient="11"]').click();
      await page.getByText("Реквизиты отсутствуют.").waitFor();
      assert.equal(await page.locator('[data-copy-recipient], [data-action="mark-paid"]').count(), 0);
    });
  });
}

for (const [engineName, engine] of Object.entries({ chromium, webkit })) {
  test(`one expanded payment checks only its snapshot in ${engineName}`, async () => {
    await withHistory({ engine }, async ({ page, changeStatus, emitPayoutChanged }) => {
      await page.locator('[data-mobile-view="recipients"]').click();
      await page.route(/\/payouts\/72\?.*check_recipient_id=11/, async (route) => {
        const query = new URL(route.request().url()).searchParams;
        assert.equal(query.get("include_replies"), "false");
        assert.equal(query.get("check_status"), "partially_failed");
        return route.fulfill({ json: {
          payout_id: 72, status: "partially_failed",
          checked_recipient: { id: 11, payment_snapshot_version: 2,
            payment_profile_snapshot: { raw_payment_details: "Новый банк · +79000000022" } },
        } });
      });
      await page.locator('[data-expand-recipient="11"]').click();
      await page.getByText("Новый банк · +79000000022").waitFor();
      await page.getByText(/Реквизиты изменились/).waitFor();
      changeStatus("completed");
      await emitPayoutChanged();
      await page.locator('[data-filter="payable"]').filter({ hasText: "Не оплачено" }).click();
      assert.deepEqual(await page.locator("[data-recipient-row]").evaluateAll((rows) =>
        rows.map((row) => row.dataset.recipientRow)), ["11", "12"]);
      assert.equal(await page.locator('[data-copy-recipient], [data-action="mark-paid"]').count(), 0);
    });
  });
}

test("focus refreshes a visible payment and interrupted events block stale copying", async () => {
  await withHistory({}, async ({ page, recipients }) => {
    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator('[data-expand-recipient="11"]').click();
    await page.getByText(/Банк Пример/).waitFor();
    const reads = [];
    page.on("request", (request) => {
      if (new URL(request.url()).pathname === "/api/admin/payouts/72") reads.push(request.url());
    });
    recipients[1].payment_snapshot_version++;
    recipients[1].payment_profile_snapshot = { raw_payment_details: "После фокуса" };
    await page.evaluate(() => {
      window.dispatchEvent(new Event("blur"));
      window.dispatchEvent(new Event("focus"));
      document.dispatchEvent(new Event("visibilitychange"));
      window.activateMiniApp();
    });
    await page.getByText("После фокуса").waitFor();
    assert.equal(reads.length, 1);
    await page.evaluate(() => { window.previousSource = window.testEvents; window.testEvents.onerror(); });
    await page.getByText(/Связь прервана/).waitFor();
    assert.equal(await page.locator("[data-copy-recipient]").getAttribute("aria-disabled"), "true");
    assert.equal(await page.locator('[data-action="mark-paid"]').count(), 0);
    assert.equal(await page.getByText("После фокуса").count(), 0);
    recipients[1].payment_snapshot_version++;
    recipients[1].payment_profile_snapshot = { raw_payment_details: "После подключения" };
    await page.getByRole("button", { name: "Подключиться снова" }).click();
    await page.waitForFunction(() => window.testEvents !== window.previousSource &&
      window.testEvents.readyState !== 2);
    await page.evaluate(() => window.testEvents.dispatchEvent(new Event("open")));
    await page.getByText("После подключения").waitFor();
    assert.equal(await page.locator("[data-copy-recipient]").getAttribute("aria-disabled"), "false");
  });
});

test("returning to the previous roster shows rows but no saved bank data before verification", async () => {
  await withHistory({}, async ({ page, row, otherRow }) => {
    await page.locator('[data-payout-history-menu="72"]').waitFor();
    await otherRow.click();
    await page.locator('[data-payout-history-menu="73"]').waitFor();
    const held = Promise.withResolvers();
    await page.route(/\/payouts\/72\?/, async (route) => {
      await held.promise;
      return route.fallback();
    });
    try {
      await row.click();
      await page.locator('[data-mobile-view="recipients"]').click();
      await page.locator('[data-expand-recipient="11"]').click();
      assert.equal(await page.locator("[data-copy-recipient]").count(), 0);
      assert.equal(await page.getByText(/Банк Пример/).count(), 0);
      assert.equal(await page.evaluate(async () => {
        const { state } = await import("/miniapp/js/store.js");
        return state.recipients.some((r) => r.payment_profile_snapshot != null);
      }), false);
    } finally {
      held.resolve();
    }
    await page.getByText(/Банк Пример/).waitFor();
    assert.equal(await page.getByText(/Реквизиты изменились/).count(), 0);
  });
});

for (const [engineName, engine] of Object.entries({ chromium, webkit })) {
  test(`opening the admin interface fetches each Mini App module once in ${engineName}`, async () => {
    await withHistory({ engine }, async ({ page, scripts }) => {
      await page.locator("#inbox-open").waitFor();
      assert.ok(scripts.includes("js/campaigns.js"));
      assert.deepEqual(scripts, [...new Set(scripts)]);
    });
  });
}
