import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { tmpdir } from "node:os";
import { extname, resolve } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const frontend = fileURLToPath(new URL("../../frontend/", import.meta.url));
const evidence = process.env.BROWSER_EVIDENCE_DIR || resolve(tmpdir(), "topsbottg-browser-evidence");
const mime = { ".html": "text/html", ".css": "text/css", ".js": "text/javascript" };
const payout = { id: 72, status: "sent", workflow_state: "awaiting_confirmation", period_label: "01.03–14.03" };

async function withHistory({ width = 320, theme = "light", deep = false, duringPage = false } = {}, scenario) {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ viewport: { width, height: 740 } });
    page.setDefaultTimeout(5000);
    const errors = [];
    const writes = [];
    let hidden = false;
    const currentPayout = { ...payout };
    const otherPayout = { ...payout, id: 73, period_label: "15.03–31.03" };
    const firstPage = Array.from({ length: 100 }, (_, index) => ({ ...payout, id: 199 - index }));
    const historyReads = [];
    const detailReads = [];
    let holdDetails;
    let respond;
    page.on("pageerror", (error) => errors.push(error.message));
    await page.addInitScript((colorScheme) => {
      window.Telegram = {
        WebApp: { initData: "test-admin", colorScheme, themeParams: {}, ready() {}, expand() {}, onEvent() {} },
      };
      window.EventSource = class extends EventTarget {
        static CLOSED = 2;
        constructor() { super(); window.testEvents = this; }
        close() {}
      };
    }, theme);
    await page.route("https://telegram.org/**", (route) => route.abort());
    await page.route("http://payout.test/miniapp/**", (route) => {
      const file = new URL(route.request().url()).pathname.slice("/miniapp/".length) || "index.html";
      return route.fulfill({ path: resolve(frontend, file), contentType: mime[extname(file)] });
    });
    await page.route("**/api/**", async (route) => {
      const { pathname, searchParams } = new URL(route.request().url());
      if (route.request().method() === "POST" && pathname.endsWith("/lifecycle/archive")) {
        assert.equal(pathname, "/api/admin/payouts/72/lifecycle/archive");
        writes.push(route.request().postDataJSON().status);
        return respond(route);
      }
      if (pathname === "/api/admin/payouts/72") {
        detailReads.push(pathname);
        if (holdDetails) await holdDetails;
        if (hidden) return route.fulfill({ status: 404, json: { detail: "payout not found" } });
      }
      if (pathname === "/api/admin/payouts") {
        historyReads.push(searchParams.get("before_id"));
        if (duringPage && historyReads.length === 2) {
          const stale = { ...currentPayout };
          markArchived();
          await page.evaluate(() => window.testEvents.dispatchEvent(new MessageEvent("payout_changed", {
            data: JSON.stringify({ payout_id: 72, reason: "archive_payout" }),
          })));
          return route.fulfill({ json: [otherPayout, stale] });
        }
      }
      const payouts = hidden ? [otherPayout] : [otherPayout, currentPayout];
      const responses = {
        "/api/admin/admin-directory": [], "/api/admin/admin-invitations": [],
        "/api/admin/me": { telegram_user_id: 123, role: "owner", is_admin: true },
        "/api/admin/events-token": { expires_in: 300 },
        "/api/admin/study-groups": [],
        "/api/admin/users": { items: [], offset: 0, has_more: false },
        "/api/admin/conversations/summary": { unread_count: 0 },
        "/api/admin/payouts": deep && !searchParams.has("before_id") ? firstPage : payouts,
        "/api/admin/payouts/72": { payout: currentPayout, recipients: [] },
        "/api/admin/payouts/73": { payout: otherPayout, recipients: [] },
        "/api/admin/payouts/72/summary": currentPayout,
      };
      assert.ok(Object.hasOwn(responses, pathname), `Unexpected API route: ${pathname}`);
      return route.fulfill({ json: responses[pathname] });
    });

    await page.goto("http://payout.test/miniapp/");
    await page.locator('[data-mobile-view="payouts"]').click();
    const row = page.locator('button[data-payout-id="72"]');
    if (deep) await page.getByRole("button", { name: "Загрузить ещё выплаты" }).click();
    if (duringPage) await page.locator(".payout-archive > summary").click();
    await row.click();
    const more = page.locator('[data-payout-history-menu="72"] summary');
    const dialog = page.locator("#confirm-dialog");
    const back = dialog.getByRole("button", { name: "Назад" });
    const close = dialog.getByRole("button", { name: "Закрыть" });
    const confirm = dialog.getByRole("button", { name: "В архив" });
    const open = async () => {
      await more.click();
      await page.getByRole("button", { name: "В архив", exact: true }).click();
      await dialog.waitFor();
    };
    const delayArchive = () => {
      const entered = Promise.withResolvers();
      respond = (route) => new Promise((done, reject) => {
        entered.resolve(async (status) => {
          if (status === 200) markArchived();
          try {
            if (status === 200) await route.fulfill({ status, json: currentPayout });
            else if (status) await route.fulfill({ status, json: { detail: "payout_status_changed" } });
            else await route.abort();
            done();
          } catch (error) {
            reject(error);
          }
        });
      });
      return entered.promise;
    };
    function markArchived() {
      if (currentPayout.status !== "cancelled") {
        currentPayout.status = "completed";
        currentPayout.workflow_state = "closed";
      }
      currentPayout.archived_at = "2026-12-20T13:00:00Z";
    }
    await scenario({
      page, row, more, dialog, back, close, confirm, open, delayArchive, writes, currentPayout, otherPayout,
      markArchived, historyReads, detailReads,
      markHidden: () => { hidden = true; },
      holdPayoutDetails: () => {
        const { promise, resolve } = Promise.withResolvers();
        holdDetails = promise;
        return resolve;
      },
    });
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
}

for (const width of [320, 390, 768, 1280]) {
  for (const theme of ["light", "dark"]) {
    test(`archiving a payout shows progress and blocks dismissal at ${width}px ${theme}`, async () => {
      await withHistory({ width, theme }, async ({ page, row, more, dialog, back, close, confirm, open, delayArchive, writes }) => {
        await open();
        assert.equal(await back.evaluate((button) => button === document.activeElement), true);
        await page.keyboard.press("Escape");
        await dialog.waitFor({ state: "hidden" });
        await page.waitForFunction(() => document.activeElement?.matches('[data-payout-history-menu="72"] summary'));
        assert.equal(await more.isVisible(), true);
        assert.deepEqual(writes, []);

        await open();
        const started = delayArchive();
        await confirm.click();
        const release = await started;
        try {
          const progress = dialog.getByText("Переносим выплату в архив…", { exact: true });
          await progress.waitFor();
          assert.equal(await progress.evaluate((element) => element === document.activeElement), true);
          for (const button of [back, close, confirm]) {
            assert.equal(await button.isDisabled(), true);
            const { x, y, width, height } = await button.boundingBox();
            await page.mouse.click(x + width / 2, y + height / 2);
          }
          for (let index = 0; index < 5; index++) {
            await page.keyboard.press("Escape");
            assert.equal(await dialog.isVisible(), true);
          }
          await page.keyboard.press("Enter");
          assert.equal(await dialog.isVisible(), true);
          assert.equal(await row.isVisible(), true);
          assert.deepEqual(writes, ["sent"]);
          const box = await dialog.boundingBox();
          assert.ok(box.x >= 0 && box.x + box.width <= width + 1);
          assert.ok(box.y >= 0 && box.y + box.height <= 741);
          await mkdir(evidence, { recursive: true });
          await page.screenshot({ path: resolve(evidence, `payout-archive-pending-${theme}-${width}.png`) });
        } finally {
          await release(200);
        }
        await dialog.waitFor({ state: "hidden" });
        await row.waitFor({ state: "hidden" });
        await page.waitForFunction(() => document.activeElement?.dataset.action === "clear-payout");
        await page.locator(".payout-archive > summary").click();
        await row.waitFor();
        assert.deepEqual(writes, ["sent"]);
      });
    });
  }
}

for (const failure of [401, 403, 503, "timeout"]) {
  test(`payout archive recovers after ${failure}`, async () => {
    await withHistory({}, async ({ page, row, dialog, back, close, confirm, open, delayArchive, writes }) => {
      if (failure === "timeout") await page.clock.install();
      await open();
      const started = delayArchive();
      await confirm.click();
      const release = await started;
      const accessLost = failure === 401 || failure === 403;
      const refreshed = !accessLost && page.waitForResponse(
        (response) => new URL(response.url()).pathname === "/api/admin/payouts" && response.ok(),
      );
      if (failure === "timeout") {
        await page.clock.fastForward(15001);
        await dialog.waitFor({ state: "hidden" });
        await release();
      } else {
        await release(failure);
      }
      await dialog.waitFor({ state: "hidden" });
      assert.deepEqual(writes, ["sent"]);
      if (accessLost) {
        await row.waitFor({ state: "hidden" });
        const message = failure === 401
          ? "Требуется вход через Telegram. Откройте Mini App заново."
          : "Недостаточно прав администратора. Проверьте доступ и откройте Mini App заново.";
        await page.getByText(message, { exact: true }).waitFor();
        return;
      }
      await refreshed;
      await page.getByText("Действие не подтверждено. Проверьте историю выплат.", { exact: true }).waitFor();
      await open();
      assert.equal(await back.isEnabled(), true);
      assert.equal(await close.isEnabled(), true);
      assert.equal(await confirm.isEnabled(), true);
      await back.click();
      await dialog.waitFor({ state: "hidden" });
      assert.deepEqual(writes, ["sent"]);
    });
  });
}

test("status conflict unlocks the dialog during SSE refresh and requires a fresh confirmation", async () => {
  await withHistory({}, async ({ page, row, more, dialog, confirm, open, delayArchive, writes, currentPayout, holdPayoutDetails }) => {
    await open();
    const started = delayArchive();
    await confirm.click();
    const releaseArchive = await started;
    const releaseDetails = holdPayoutDetails();
    const nextDetailRequest = () => page.waitForRequest((request) =>
      new URL(request.url()).pathname === "/api/admin/payouts/72" && request.method() === "GET");
    try {
      currentPayout.status = "completed";
      currentPayout.workflow_state = "closed";
      const refreshing = nextDetailRequest();
      await releaseArchive(409);
      await refreshing;
      const sseRefresh = nextDetailRequest();
      await page.evaluate(() => {
        window.testEvents.dispatchEvent(new MessageEvent("payout_recipients_changed", {
          data: JSON.stringify({ payout_id: 72 }),
        }));
      });
      await sseRefresh;
      await dialog.waitFor({ state: "hidden" });
      await page.getByText(/Выплата изменилась/).waitFor();
      await more.click();
      await page.getByRole("button", { name: "В архив", exact: true }).click();
      await page.getByText("Дождитесь обновления статуса выплаты.", { exact: true }).waitFor();
      assert.equal(await dialog.isVisible(), false);
      assert.equal(await row.isVisible(), true);
      assert.deepEqual(writes, ["sent"]);
    } finally {
      releaseDetails();
    }
    await page.locator("#history-current-context").getByText(/Закрыта/).waitFor();
    if (await more.evaluate((element) => !element.parentElement.open)) await more.click();
    await page.getByRole("button", { name: "В архив", exact: true }).click();
    await dialog.waitFor();
    assert.deepEqual(writes, ["sent"]);
    const retried = delayArchive();
    await dialog.getByRole("button", { name: "В архив", exact: true }).click();
    await (await retried)(200);
    await row.waitFor({ state: "hidden" });
    assert.deepEqual(writes, ["sent", "completed"]);
  });
});

for (const moveFocus of [false, true]) {
  const target = moveFocus ? "the editor" : "the history tab";
  test(`late 404 after a lost archive response leaves focus on ${target}`, async () => {
    await withHistory({}, async ({ page, row, more, dialog, confirm, open, delayArchive, writes, markHidden, holdPayoutDetails }) => {
      await open();
      const started = delayArchive();
      await confirm.click();
      const releaseArchive = await started;
      const releaseDetails = holdPayoutDetails();
      const detailRequested = page.waitForRequest((request) =>
        new URL(request.url()).pathname === "/api/admin/payouts/72" && request.method() === "GET");
      try {
        markHidden();
        await releaseArchive();
        await detailRequested;
        await dialog.waitFor({ state: "hidden" });
        await page.waitForFunction(() => document.activeElement?.matches('[data-payout-history-menu="72"] summary'));
        if (moveFocus) {
          await page.locator('[data-mobile-view="composer"]').click();
          await page.locator("#message-before").focus();
        }
      } finally {
        releaseDetails();
      }
      await more.waitFor({ state: "detached" });
      await row.waitFor({ state: "detached" });
      const expected = moveFocus ? "#message-before" : '[data-mobile-view="payouts"]';
      assert.equal(await page.locator(expected).evaluate((element) => element === document.activeElement), true);
      assert.deepEqual(writes, ["sent"]);
      await mkdir(evidence, { recursive: true });
      await page.screenshot({ path: resolve(evidence, `payout-archive-late-404-${moveFocus ? "editor" : "history"}.png`) });
    });
  });
}

test("clearing the selected payout returns focus to history", async () => {
  await withHistory({}, async ({ page, row, more, writes }) => {
    await more.waitFor();
    const clear = page.getByRole("button", { name: "Снять выбор", exact: true });
    await clear.focus();
    await clear.press("Enter");
    await more.waitFor({ state: "detached" });
    assert.equal(await page.locator('[data-mobile-view="payouts"]').evaluate((element) => element === document.activeElement), true);
    assert.equal(await row.isVisible(), true);
    assert.deepEqual(writes, []);
  });
});

test("Tab focus on a neighboring payout survives background renders and a late 404", async () => {
  await withHistory({}, async ({ page, row, more, dialog, confirm, open, delayArchive, writes, markHidden, holdPayoutDetails, otherPayout }) => {
    await open();
    const started = delayArchive();
    await confirm.click();
    const releaseArchive = await started;
    const releaseDetails = holdPayoutDetails();
    const detailRequested = page.waitForRequest((request) =>
      new URL(request.url()).pathname === "/api/admin/payouts/72" && request.method() === "GET");
    const neighbor = page.locator('button[data-payout-id="73"]');
    const assertNeighborFocused = async () => {
      assert.equal(await neighbor.evaluate((node) => node === document.activeElement), true);
    };
    const refreshNeighbor = async (period) => {
      otherPayout.period_label = period;
      await page.evaluate(() => {
        window.testEvents.dispatchEvent(new MessageEvent("payouts_changed", { data: "{}" }));
      });
      await neighbor.getByText(`#73 · ${period}`, { exact: true }).waitFor();
      await assertNeighborFocused();
    };
    try {
      markHidden();
      await releaseArchive();
      await detailRequested;
      await dialog.waitFor({ state: "hidden" });
      await row.waitFor({ state: "detached" });
      await page.waitForFunction(() => document.activeElement?.matches('[data-payout-history-menu="72"] summary'));
      await page.keyboard.press("Tab");
      await assertNeighborFocused();
      await refreshNeighbor("16.03–31.03");
    } finally {
      releaseDetails();
    }
    await more.waitFor({ state: "detached" });
    await assertNeighborFocused();
    await refreshNeighbor("17.03–31.03");
    assert.deepEqual(writes, ["sent"]);
  });
});

for (const moveToEditor of [false, true]) {
  const target = moveToEditor ? "the editor" : "the next payout";
  test(`a queued dialog close leaves keyboard focus on ${target}`, async () => {
    await withHistory({}, async ({ page, row, more, dialog, confirm, open, delayArchive, writes, markHidden, holdPayoutDetails }) => {
      await dialog.evaluate((node) => {
        // Hold delivery of the native close event while the keyboard moves focus.
        node.addEventListener("close", (event) => {
          event.stopImmediatePropagation();
          node.dataset.closeHeld = "";
        }, { capture: true, once: true });
      });
      await open();
      const started = delayArchive();
      await confirm.click();
      const releaseArchive = await started;
      const releaseDetails = holdPayoutDetails();
      const neighbor = page.locator('button[data-payout-id="73"]');
      const editor = page.locator("#message-before");
      try {
        markHidden();
        await releaseArchive();
        await dialog.waitFor({ state: "hidden" });
        await page.locator("#confirm-dialog[data-close-held]").waitFor({ state: "attached" });
        await row.waitFor({ state: "detached" });
        await page.waitForFunction(() => document.activeElement?.matches('[data-payout-history-menu="72"] summary'));
        await page.keyboard.press("Tab");
        await page.keyboard.press("Shift+Tab");
        await page.keyboard.press("Tab");
        assert.equal(await neighbor.evaluate((node) => node === document.activeElement), true);
        if (moveToEditor) {
          await page.locator('[data-mobile-view="composer"]').click();
          await editor.focus();
        }
        await dialog.evaluate((node) => node.dispatchEvent(new Event("close")));
        const focused = moveToEditor ? editor : neighbor;
        assert.equal(await focused.evaluate((node) => node === document.activeElement), true);
      } finally {
        releaseDetails();
      }
      await more.waitFor({ state: "detached" });
      const focused = moveToEditor ? editor : neighbor;
      assert.equal(await focused.evaluate((node) => node === document.activeElement), true);
      assert.deepEqual(writes, ["sent"]);
    });
  });
}

test("an archive event updates a nonselected item on a deeper history page", async () => {
  await withHistory({ deep: true }, async ({ page, row, markArchived, historyReads, detailReads }) => {
    await page.locator('button[data-payout-id="73"]').click();
    await page.locator("#history-current-context").getByText(/Текущая: #73/).waitFor();
    assert.deepEqual(historyReads, [null, "100"]);
    assert.equal(detailReads.length, 1);
    markArchived();
    await page.evaluate(() => {
      for (const type of ["payout_changed", "payouts_changed"]) {
        window.testEvents.dispatchEvent(new MessageEvent(type, {
          data: JSON.stringify({ payout_id: 72, reason: "archive_payout" }),
        }));
      }
    });
    const archive = page.locator(".payout-archive");
    await archive.locator("summary").click();
    assert.equal(await archive.locator(row).count(), 1);
    await row.getByText("Закрыта", { exact: true }).waitFor();
    assert.deepEqual(historyReads, [null, "100"]);
    assert.equal(detailReads.length, 1);
    await page.locator("#history-current-context").getByText(/Текущая: #73/).waitFor();
  });
});

test("an archive event racing a previously unseen page cannot restore an active row", async () => {
  await withHistory({ deep: true, duringPage: true }, async ({ page, row, historyReads }) => {
    await row.getByText("Закрыта", { exact: true }).waitFor();
    assert.deepEqual(historyReads, [null, "100", "100"]);
    assert.equal(await page.locator(".payout-archive").locator(row).count(), 1);
    assert.equal(await page.locator("[data-payout-history-menu]").count(), 0);
  });
});
