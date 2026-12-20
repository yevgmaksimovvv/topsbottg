import assert from "node:assert/strict";
import { createServer } from "node:http";
import { mkdir, readFile } from "node:fs/promises";
import { extname, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { tmpdir } from "node:os";
import { test } from "node:test";
import { chromium } from "playwright";
import { installResponseCheckpoints, waitForResponseCheckpoint } from "./response-checkpoint.mjs";

const repository = resolve(fileURLToPath(new URL("../..", import.meta.url)));
const frontend = resolve(repository, "frontend");
const evidence = process.env.BROWSER_EVIDENCE_DIR || resolve(tmpdir(), "topsbottg-browser-evidence");
const mime = {
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
};

async function withPayoutFixture(run, { existingDraft = false } = {}) {
  let users = [];
  let payout40Recipients = [];
  let sentRecipients = [];
  let renamedUserId = null;
  const originalDetails = `Сбербанк · + 7 (911) 00-7-38 93\nПолучатель: ${"Очень длинные данные ".repeat(5)}`;
  let historicalRecipients = [
    {
      id: 501,
      user_id: 1,
      full_name:
        "Александр Фамилия с очень длинным именем для проверки переноса строк",
      status: "payment_received",
      payment_profile_snapshot: {
        raw_payment_details: originalDetails,
      },
      payment_snapshot_version: 1,
    },
    {
      id: 502,
      user_id: 2,
      full_name: "Мария Петрова",
      status: "failed",
      failure_reason: "Ошибка отправки",
    },
    {
      id: 503,
      user_id: 3,
      full_name: "Иван Иванов",
      status: "paid",
      payment_profile_snapshot: {
        raw_payment_details: "Номер карты 0000 0000 0000 0000",
      },
      paid_note: "выплачено",
    },
    ...Array.from({ length: 30 }, (_, index) => ({
      id: 700 + index,
      user_id: 20 + index,
      full_name: `Ожидающий получатель ${index + 1}`,
      status: "pending",
    })),
  ];
  const payouts = [
    {
      id: 38,
      status: "sent",
      workflow_state: "awaiting_confirmation",
      paid_recipient_count: 0,
      recipient_count: 1,
      period_start_day: 1,
      period_start_month: 11,
      period_end_day: 7,
      period_end_month: 11,
      period_label: "01.11 – 07.11",
    },
    {
      id: 40,
      status: "draft",
      workflow_state: "draft",
      paid_recipient_count: 0,
      recipient_count: 0,
      period_start_day: 8,
      period_start_month: 11,
      period_end_day: 14,
      period_end_month: 11,
      period_label: "08.11 – 14.11",
    },
    {
      id: 37,
      status: "sent",
      workflow_state: "awaiting_confirmation",
      paid_recipient_count: 0,
      recipient_count: 1,
      period_start_day: 25,
      period_start_month: 10,
      period_end_day: 31,
      period_end_month: 10,
      period_label: "25.10 – 31.10",
    },
  ];
  const draftPayout = (id, body) => ({
    id,
    status: "draft",
    workflow_state: "draft",
    paid_recipient_count: 0,
    recipient_count: 0,
    period_start_day: body.period_start_day,
    period_start_month: body.period_start_month,
    period_end_day: body.period_end_day,
    period_end_month: body.period_end_month,
    period_label: `${String(body.period_start_day).padStart(2, "0")}.${String(body.period_start_month).padStart(2, "0")} – ${String(body.period_end_day).padStart(2, "0")}.${String(body.period_end_month).padStart(2, "0")}`,
  });
  if (existingDraft) payouts.unshift(draftPayout(39, {
    period_start_day: 1, period_start_month: 11,
    period_end_day: 7, period_end_month: 11,
  }));
  const requestLog = [];
  const unhandledApiRequests = [];
  const delayedRequests = new Map();
  let nextCheckpoint = 0;
  const delayNextRequest = (path) => {
    const id = String(++nextCheckpoint);
    const { promise, resolve } = Promise.withResolvers();
    const queue = delayedRequests.get(path) || [];
    queue.push({ promise, id });
    delayedRequests.set(path, queue);
    return { id, release: resolve };
  };
  let sendCalls = 0;
  const sentUserIds = [];
  let markPaidCalls = 0;
  let staleMarkPaid = false;
  let failConflictRefresh = false;
  let conflictRefreshShouldFail = false;
  let createPayoutCalls = existingDraft ? 1 : 0;
  const failedPayoutDetails = new Set();
  let server;
  let browser;
  let eventStream;

  server = createServer(async (request, response) => {
    const pathname = decodeURIComponent(
      new URL(request.url, "http://localhost").pathname,
    );
    if (request.method === "GET" && pathname === "/api/admin/events") {
      eventStream = response;
      response.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
      });
      response.write(": connected\n\n");
      return;
    }
    const relative = pathname.replace(/^\/miniapp\/?/, "") || "index.html";
    const file = resolve(frontend, relative);
    if (
      !file.startsWith(`${frontend}${sep}`) &&
      file !== resolve(frontend, "index.html")
    )
      return response.writeHead(403).end();
    try {
      response.writeHead(200, {
        "Content-Type": mime[extname(file)] || "application/octet-stream",
      });
      response.end(await readFile(file));
    } catch {
      response.writeHead(404).end("Not found");
    }
  });
  await new Promise((done) => server.listen(0, "127.0.0.1", done));

  try {
    browser = await chromium.launch({ headless: true });
    const context = await browser.newContext({
      viewport: { width: 390, height: 844 },
      permissions: ["clipboard-read", "clipboard-write"],
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    const pageErrors = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await installResponseCheckpoints(page);
    await page.addInitScript(() => {
      const callbacks = {};
      const NativeEventSource = window.EventSource;
      window.EventSource = class extends NativeEventSource {
        constructor(...args) {
          super(...args);
          window.__adminEvents = this;
        }
      };
      window.Telegram = {
        WebApp: {
          initData: "test-admin-init-data",
          colorScheme: "light",
          themeParams: {},
          viewportHeight: innerHeight,
          safeAreaInset: { bottom: 0 },
          contentSafeAreaInset: { bottom: 0 },
          ready() {},
          expand() {},
          onEvent(name, callback) {
            (callbacks[name] ??= []).push(callback);
          },
          __callbacks: callbacks,
        },
      };
    });
    await page.route("https://telegram.org/**", (route) => route.abort());
    await page.route("**/api/**", async (route) => {
      const req = route.request();
      const url = new URL(req.url());
      const path = url.pathname;
      const method = req.method();
      if (method === "GET" && path === "/api/admin/events") return route.continue();
      if (method === "POST" && path.endsWith("/send-preview")) {
        const ids = req.postDataJSON().user_ids;
        return route.fulfill({ json: {
          recipient_count: ids.length,
          recipients: ids.map((id) => ({
            user_id: id, full_name: users.find((user) => user.id === id)?.full_name,
            registered: true, saved: false,
          })),
        } });
      }
      const supported =
        (method === "POST" && path === "/api/admin/events-token") ||
        (method === "GET" && path === "/api/admin/users") ||
        (method === "GET" && path === "/api/admin/study-groups") ||
        (method === "GET" && path === "/api/admin/me") ||
        (method === "GET" && path === "/api/admin/conversations/summary") ||
        ((method === "GET" || method === "POST") && path === "/api/admin/payouts") ||
        (method === "GET" && new RegExp("^/api/admin/payouts/[0-9]+$").test(path)) ||
        (method === "GET" && new RegExp("^/api/admin/payouts/[0-9]+/recipients$").test(path)) ||
        (method === "POST" && new RegExp("^/api/admin/payouts/[0-9]+/send-selected-v2$").test(path)) ||
        (method === "POST" && new RegExp("^/api/admin/payouts/[0-9]+/recipients/[0-9]+/mark-paid$").test(path));
      if (!supported) {
        unhandledApiRequests.push(`${method} ${path}`);
        return route.fulfill({
          status: 501,
          contentType: "application/json",
          body: JSON.stringify({ detail: "Unhandled mock API route" }),
        });
      }
      let conflict = false;
      requestLog.push({
        path,
        method,
        search: url.searchParams.get("search") || "",
        studyGroupId: url.searchParams.get("study_group_id") || "",
        body: method === "POST" ? req.postDataJSON() : null,
      });
      if (method === "POST" && path.endsWith("/send-selected-v2")) {
        sendCalls += 1;
        sentUserIds.push(req.postDataJSON().user_ids);
      }
      if (method === "POST" && path.endsWith("/mark-paid")) {
        markPaidCalls += 1;
        if (staleMarkPaid) {
          staleMarkPaid = false;
          conflict = true;
        }
      }
      const requestQueue = delayedRequests.get(path);
      const delayedRequest = requestQueue?.shift();
      if (requestQueue && !requestQueue.length) delayedRequests.delete(path);
      const headers = delayedRequest ? { "x-test-checkpoint": delayedRequest.id } : undefined;
      if (delayedRequest) {
        const result = await delayedRequest.promise;
        if (result?.status) {
          return route.fulfill({
            status: result.status,
            headers,
            contentType: "application/json",
            body: JSON.stringify({ detail: result.detail || "Request failed" }),
          });
        }
      }
      if (conflict) {
        conflictRefreshShouldFail = failConflictRefresh;
        historicalRecipients = historicalRecipients.map((recipient) => recipient.id === 501
          ? { ...recipient, payment_snapshot_version: 2, payment_snapshot_updated_at: "2026-11-08T12:00:00Z", payment_profile_snapshot: { raw_payment_details: "Updated details" } }
          : recipient);
        return route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: "payment_details_changed" }) });
      }
      let data = {};
      if (path.endsWith("/events-token")) data = { token: "browser-test" };
      else if (path.endsWith("/conversations/summary")) data = { unread_count: 0 };
      else if (path.endsWith("/admin/me"))
        data = { telegram_user_id: 123, is_admin: true, role: "owner" };
      else if (path.endsWith("/admin/study-groups"))
        data = [
          { id: 1, code: "М3О-207СВ-25" },
          { id: 2, code: "М3О-208СВ-25" },
        ];
      else if (path.endsWith("/admin/users")) {
        const search = url.searchParams.get("search") || "";
        const studyGroupId = url.searchParams.get("study_group_id") || "";
        const offset = Number(url.searchParams.get("offset") || 0);
        if (search === "empty")
          data = { items: [], offset: 0, has_more: false };
        else if (search === "load-error")
          return route.fulfill({
            status: 503,
            contentType: "application/json",
            body: JSON.stringify({ detail: "Search unavailable" }),
          });
        else if (search)
          data = {
            items: studyGroupId && studyGroupId !== "1" ? [] : [{
              id: 901,
              full_name: "Найденный пользователь",
              study_group: { id: 1, code: "М3О-207СВ-25" },
            }],
            offset: 0,
            has_more: false,
          };
        else {
          const allUsers = Array.from({ length: 120 }, (_, index) => {
            const id = index + 1;
            const group = id % 3 === 0
              ? { id: 2, code: "М3О-208СВ-25" }
              : id % 2 === 0
                ? { id: 1, code: "М3О-207СВ-25" }
                : null;
            return {
              id,
              full_name: `${renamedUserId === id ? "Новое ФИО" : "Пользователь"} ${id} с длинной фамилией для плотного списка`,
              study_group: group,
            };
          });
          const matching = studyGroupId
            ? allUsers.filter((user) => String(user.study_group?.id) === studyGroupId)
            : allUsers;
          const items = matching.slice(offset, offset + 50);
          data = { items, offset, has_more: offset + items.length < matching.length };
          if (!studyGroupId) users = [...users.slice(0, offset), ...items];
        }
      } else if (path.endsWith("/admin/payouts") && method === "GET")
        data = payouts;
      else if (path.endsWith("/admin/payouts") && method === "POST") {
        const body = req.postDataJSON();
        const payoutId = createPayoutCalls++ === 0 ? 39 : 41;
        data = draftPayout(payoutId, body);
        payouts.unshift(data);
      } else if (/\/admin\/payouts\/\d+$/.test(path)) {
        const id = Number(path.split("/").at(-1));
        if (failedPayoutDetails.has(id))
          return route.fulfill({
            status: 503,
            contentType: "application/json",
            body: JSON.stringify({ detail: "Payout unavailable" }),
          });
        data = { payout: payouts.find((payout) => payout.id === id) || null };
      } else if (path.endsWith("/recipients") && method === "GET") {
        const payoutId = Number(path.split("/").at(-2));
        if (payoutId === 38 && conflictRefreshShouldFail) {
          conflictRefreshShouldFail = false;
          return route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "Recipient refresh unavailable" }) });
        }
        data = { 38: historicalRecipients, 39: sentRecipients, 40: payout40Recipients }[payoutId] ?? [];
      } else if (path.endsWith("/send-selected-v2")) {
        const payout = payouts.find(
          (item) => item.id === Number(path.split("/").at(-2)),
        );
        payout.status = "sent";
        sentRecipients = req.postDataJSON().user_ids.map((userId, index) => ({
          id: 600 + index,
          user_id: userId,
          full_name:
            users.find((user) => user.id === userId)?.full_name ||
            `Получатель ${userId}`,
          status: "sent",
        }));
        payout.workflow_state = "awaiting_confirmation";
        payout.recipient_count = sentRecipients.length;
        data = { payout_id: payout.id, status: "queued", recipient_count: sentRecipients.length };
      } else if (path.endsWith("/mark-paid")) {
        const id = Number(path.split("/").at(-2));
        historicalRecipients = historicalRecipients.map((recipient) =>
          recipient.id === id ? { ...recipient, status: "paid" } : recipient,
        );
        return route.fulfill({ status: 204, body: "" });
      }
      return route.fulfill({
        status: 200,
        headers,
        contentType: "application/json",
        body: JSON.stringify(data),
      });
    });

    await page.goto(`http://127.0.0.1:${server.address().port}/miniapp/`);
    await mkdir(evidence, { recursive: true });
    await page
      .locator('[data-screen="composer"]')
      .waitFor({ state: "visible" });
    const openPayoutUsers = async (id) => {
      await page.locator('[data-mobile-view="payouts"]').click();
      await page.locator(`.payout-row[data-payout-id="${id}"]`).click();
      await page.locator('[data-mobile-view="users"]').click();
      await page.waitForFunction(async (id) => {
        const { state } = await import("/miniapp/js/store.js");
        return state.selectedPayoutDetail?.payout?.id === id && !state.loading.recipients;
      }, id);
    };
    const assertVisibleSelection = async (expected) => {
      const observed = await page.locator("input[data-user-id]").evaluateAll((inputs) =>
        inputs.filter((input) => input.checked).map((input) => Number(input.dataset.userId)),
      );
      assert.deepEqual(observed, expected);
      const classes = await page.locator("[data-user-row]").evaluateAll((rows) =>
        rows.filter((row) => row.classList.contains("selected")).map((row) => Number(row.dataset.userRow)),
      );
      assert.deepEqual(classes, expected);
      assert.equal(await page.locator("#selected-count").innerText(), `${expected.length} ${expected.length === 1 ? "получатель" : "получателя"}`);
    };
    const copyPhone = page.locator('[data-copy-recipient="501"]');
    const clipboard = () => page.evaluate(() => navigator.clipboard.readText());
    const waitForToast = (message) => page.locator("#toast").getByText(message, { exact: true }).waitFor();
    await run({
      page, payouts, originalDetails, requestLog, delayNextRequest, openPayoutUsers,
      assertVisibleSelection, copyPhone, clipboard, waitForToast, eventStream: () => eventStream,
      updateHistoricalRecipients: (update) => { historicalRecipients = update(historicalRecipients); },
      getHistoricalRecipients: () => historicalRecipients,
      setPayout40Recipients: (recipients) => { payout40Recipients = recipients; },
      resetSentRecipients: () => { sentRecipients = []; },
      renameUser: (id) => { renamedUserId = id; },
      sendCalls: () => sendCalls, sentUserIds, markPaidCalls: () => markPaidCalls,
      failedPayoutDetails,
      failMarkPaid: ({ refresh = false } = {}) => { staleMarkPaid = true; failConflictRefresh = refresh; },
    });
    assert.deepEqual(unhandledApiRequests, [], `Unexpected mocked API routes: ${unhandledApiRequests.join(', ')}`);
    assert.deepEqual(pageErrors, []);
    await context.close();
  } finally {
    await browser?.close();
    await new Promise((done, reject) =>
      server.close((error) => (error ? reject(error) : done())),
    );
  }
}


test("Mini App retries draft creation with the same body and key after losing the response", async () => {
  await withPayoutFixture(async ({ page, payouts }) => {
    const attempts = [];
    const drafts = new Map();
    await page.route(/\/api\/admin\/payouts$/, async (route) => {
      const request = route.request();
      if (request.method() !== "POST") return route.fallback();
      const key = request.headers()["idempotency-key"];
      attempts.push({ key, body: request.postData() });
      if (!drafts.has(key)) {
        const payout = { id: 41 + drafts.size, status: "draft", ...request.postDataJSON() };
        drafts.set(key, payout);
        payouts.unshift(payout);
      }
      if (attempts.length === 1) return route.abort("connectionreset");
      return route.fulfill({ json: drafts.get(key) });
    });
    const create = page.locator('[data-action="create-payout"]');
    const before = page.locator("#message-before");
    await page.locator("#period-start").fill("01.11");
    await page.locator("#period-end").fill("07.11");
    await before.fill("Тестовая выплата за период ");
    await create.dblclick({ delay: 140 });
    await page.getByText("Сервер не подтвердил результат.", { exact: false }).waitFor();
    assert.equal(attempts.length, 1);
    assert.equal(await create.innerText(), "Повторить запрос");
    assert.equal(await create.evaluate((button) => document.activeElement === button), true);
    assert.equal(await before.evaluate((node) => node.readOnly), true);
    await before.evaluate((node) => {
      const clipboardData = new DataTransfer();
      clipboardData.setData("text/plain", "Другой текст");
      node.dispatchEvent(new ClipboardEvent("paste", { bubbles: true, cancelable: true, clipboardData }));
    });
    assert.equal(await before.inputValue(), "Тестовая выплата за период ");

    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('[data-mobile-view="composer"]').click();
    await create.dblclick({ delay: 140 });
    await page.locator("#create-success").getByText(/Выплата #41 создана/).waitFor();
    assert.equal(await page.locator("#create-success").evaluate((node) => document.activeElement === node), true);
    assert.equal(await create.isDisabled(), true);
    assert.equal(attempts.length, 2);
    assert.equal(JSON.parse(attempts[0].body).require_idempotency, true);
    assert.match(attempts[0].key, /^[0-9a-f]{32}$/);
    assert.deepEqual(attempts[1], attempts[0]);
    assert.equal(drafts.size, 1);

    await page.getByRole("button", { name: "Начать новую выплату" }).click();
    assert.equal(attempts.length, 2);
    await create.dblclick({ delay: 140 });
    await page.locator("#create-success").getByText(/Выплата #42 создана/).waitFor();
    assert.equal(await create.isDisabled(), true);
    assert.equal(attempts.length, 3);
    assert.notEqual(attempts[2].key, attempts[0].key);
    assert.equal(attempts[2].body, attempts[0].body);
    assert.equal(drafts.size, 2);
  });
});

test("Mini App confirms replacing an unresolved creation attempt and clears it on revoked access", async () => {
  await withPayoutFixture(async ({ page }) => {
    const attempts = [];
    await page.route(/\/api\/admin\/payouts$/, async (route) => {
      const request = route.request();
      if (request.method() !== "POST") return route.fallback();
      attempts.push({ key: request.headers()["idempotency-key"], body: request.postDataJSON() });
      if (attempts.length < 3) return route.fulfill({ status: 503, json: { detail: "Synthetic outage" } });
      return route.fulfill({ status: 403, json: { detail: "admin only" } });
    });

    const create = page.locator('[data-action="create-payout"]');
    const next = page.getByRole("button", { name: "Начать новую выплату" });
    const dialog = page.getByRole("dialog", { name: "Начать новую выплату?" });
    const before = page.locator("#message-before");
    await page.locator("#period-start").fill("01.11");
    await page.locator("#period-end").fill("07.11");
    await before.fill("Исходный тестовый текст ");
    await create.click();
    await next.click();
    await dialog.getByRole("button", { name: "Отмена" }).click();
    await next.waitFor();
    await page.waitForFunction(() => document.activeElement?.dataset.action === "new-payout-intent");
    assert.equal(await create.innerText(), "Повторить запрос");
    await next.click();
    // An earlier native close can arrive after this confirmation has reopened.
    await dialog.dispatchEvent("close");
    await dialog.getByRole("button", { name: "Начать новую", exact: true }).click();
    await next.waitFor({ state: "hidden" });
    await page.waitForFunction(() => document.activeElement?.id === "period-start");
    assert.equal(attempts.length, 1);

    await before.fill("Новый тестовый текст ");
    await create.click();
    await next.waitFor();
    assert.notEqual(attempts[1].key, attempts[0].key);
    assert.equal(attempts[1].body.message_before_period, "Новый тестовый текст ");
    await create.click();
    await page.locator("#auth-banner").waitFor();
    assert.deepEqual(attempts[2], attempts[1]);
    assert.equal(await before.inputValue(), "");
    assert.equal(await create.isDisabled(), true);
    assert.equal(await next.isVisible(), false);
  });
});

test("Mini App keeps the original create intent when the API rejects the compatibility flag", async () => {
  await withPayoutFixture(async ({ page }) => {
    const attempts = [];
    await page.route(/\/api\/admin\/payouts$/, async (route) => {
      const request = route.request();
      if (request.method() !== "POST") return route.fallback();
      const body = request.postDataJSON();
      attempts.push({ key: request.headers()["idempotency-key"], body });
      if (attempts.length === 2) return route.abort("connectionreset");
      assert.equal(body.require_idempotency, true);
      return route.fulfill({ status: 422, json: {
        detail: [{ type: "extra_forbidden", loc: ["body", "require_idempotency"] }],
      } });
    });
    const create = page.locator('[data-action="create-payout"]');
    const history = page.getByRole("button", { name: "Проверить историю выплат" });
    await page.locator("#period-start").fill("01.11");
    await page.locator("#period-end").fill("07.11");
    await create.click();
    await history.waitFor();
    const disconnect = page.waitForEvent("requestfailed", (request) =>
      request.method() === "POST" && request.url().endsWith("/api/admin/payouts"),
    );
    await create.click();
    await disconnect;
    await history.waitFor();
    await create.click();
    await history.waitFor();
    assert.equal(attempts.length, 3);
    assert.deepEqual(attempts[1], attempts[0]);
    assert.deepEqual(attempts[2], attempts[0]);
    await history.press("Enter");
    await page.locator('[data-screen="payouts"]').waitFor();
    assert.equal(await page.locator('[data-mobile-view="payouts"]').evaluate((node) => document.activeElement === node), true);
    await page.locator('[data-mobile-view="composer"]').click();
    await history.waitFor();
    assert.equal(await page.locator("#period-start").evaluate((field) => field.readOnly), true);
  });
});

test("Mini App keeps user-moved focus and suppresses repeated Enter during creation", async () => {
  await withPayoutFixture(async ({ page, delayNextRequest, requestLog, openPayoutUsers }) => {
    await page.locator("#period-start").fill("01.11");
    await page.locator("#period-end").fill("07.11");
    const create = page.locator('[data-action="create-payout"]');
    const attempts = () => requestLog.filter(({ path, method }) =>
      path === "/api/admin/payouts" && method === "POST").length;
    await create.focus();
    await page.keyboard.down("Enter");
    await page.locator("#create-success").waitFor();
    await page.keyboard.down("Enter");
    await page.keyboard.up("Enter");
    assert.equal(attempts(), 1);
    assert.equal(await page.locator("#create-success").evaluate((node) => document.activeElement === node), true);

    await page.getByRole("button", { name: "Начать новую выплату" }).press("Enter");
    assert.equal(await page.locator("#period-start").evaluate((node) => document.activeElement === node), true);
    const delayed = delayNextRequest("/api/admin/payouts");
    try {
      await create.focus();
      await page.keyboard.down("Enter");
      await page.waitForFunction(() => document.activeElement?.getAttribute("aria-disabled") === "true");
      await page.keyboard.down("Enter");
      await page.keyboard.up("Enter");
      await page.keyboard.press("Shift+Tab");
      const preview = page.locator('[data-action="toggle-preview"]');
      assert.equal(await preview.evaluate((node) => document.activeElement === node), true);
      delayed.release();
      await page.locator("#create-success").waitFor();
      assert.equal(await preview.evaluate((node) => document.activeElement === node), true);
      assert.equal(attempts(), 2);
    } finally {
      delayed.release();
    }

    await openPayoutUsers(38);
    await page.locator('[data-mobile-view="composer"]').click();
    const selection = page.locator('#create-success [data-action="go-selection"]');
    const delayedSelection = delayNextRequest("/api/admin/payouts/41");
    const selectionRequested = page.waitForRequest((request) =>
      new URL(request.url()).pathname === "/api/admin/payouts/41",
    );
    try {
      await selection.press("Enter");
      await selectionRequested;
      const preview = page.locator('[data-action="toggle-preview"]');
      await page.keyboard.press("Shift+Tab");
      await preview.focus();
      delayedSelection.release();
      await page.waitForFunction(async () => {
        const { state } = await import("/miniapp/js/store.js");
        return state.selectedPayoutDetail?.payout?.id === 41 && !state.loading.recipients;
      });
      assert.equal(await preview.evaluate((node) => document.activeElement === node), true);
      assert.equal(await page.locator('[data-screen="composer"]').isVisible(), true);
      await selection.press("Enter");
      const usersTab = page.locator('[data-mobile-view="users"]');
      assert.equal(await usersTab.evaluate((node) => document.activeElement === node), true);
    } finally {
      delayedSelection.release();
    }
  });
});

test("Mini App editor and creation", async () => {
  await withPayoutFixture(async ({ page, requestLog }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator('[data-mobile-view="composer"]').click();
    await page.locator("#period-start").fill("31.04");
    await page.locator('[data-action="create-payout"]').click();
    assert.match(
      await page.locator("#payout-validation").innerText(),
      /Проверьте даты/,
    );
    await page.locator("#period-start").fill("01.11");
    await page.locator("#period-end").fill("07.11");
    const editor = page.locator("#message-before");
    await editor.fill("A🙂B");
    await editor.press("ControlOrMeta+A");
    await editor.pressSequentially("🙂x");
    await editor.press("ControlOrMeta+Z");
    await editor.press("ControlOrMeta+Z");
    assert.equal(await editor.inputValue(), "A🙂B");
    const redo = process.platform === "darwin" ? "Meta+Shift+Z" : "Control+Y";
    await editor.press(redo);
    await editor.press(redo);
    assert.equal(await editor.inputValue(), "🙂x");
    await page.evaluate(() => navigator.clipboard.writeText("🙂".repeat(4000)));
    await editor.press("ControlOrMeta+A");
    await editor.press("ControlOrMeta+V");
    assert.equal(
      Number(
        (await page.locator("#message-count").innerText()).split(" / ")[0],
      ),
      3500,
    );
    await editor.evaluate((element) => {
      element.dispatchEvent(
        new CompositionEvent("compositionstart", { bubbles: true }),
      );
      element.value = "Ω".repeat(4000);
      element.dispatchEvent(
        new InputEvent("input", {
          bubbles: true,
          inputType: "insertCompositionText",
          data: "Ω",
          isComposing: true,
        }),
      );
      element.dispatchEvent(
        new CompositionEvent("compositionend", { bubbles: true, data: "Ω" }),
      );
    });
    await page.waitForFunction(() => {
      const value = document.querySelector("#message-before").value;
      return value.startsWith("Ω") && value.length < 4000 &&
        Number(document.querySelector("#message-count").innerText.split(" / ")[0]) === 3500;
    });
    assert.ok(
      Number(
        (await page.locator("#message-count").innerText()).split(" / ")[0],
      ) <= 3500,
    );
    await editor.press("End");
    await editor.pressSequentially("x");
    assert.ok(
      Number(
        (await page.locator("#message-count").innerText()).split(" / ")[0],
      ) <= 3500,
    );
    await editor.press("Backspace");
    assert.ok(
      Number(
        (await page.locator("#message-count").innerText()).split(" / ")[0],
      ) < 3500,
    );
    await editor.fill("Длинный текст 🙂\n".repeat(50));
    await page.locator("#period-start").fill("31.04");
    assert.equal(
      await page.locator("#period-start").evaluate((node) => node === document.activeElement),
      true,
    );
    await page.locator("#period-start").fill("01.11");
    await page.locator("#period-end").fill("08.11");
    assert.equal(
      await page.locator("#period-end").evaluate((node) => node !== document.activeElement),
      true,
    );
    await page.locator('[data-action="toggle-preview"]').click();
    assert.equal(await page.locator("#preview-dialog").evaluate((dialog) => dialog.open), true);
    assert.ok(await page.locator("#preview").evaluate((node) => node.scrollHeight > node.clientHeight));
    assert.ok((await page.locator("#preview").innerText()).length > 1000);
    await page.screenshot({ path: resolve(evidence, "light-preview-dialog.png") });
    await page.evaluate(() => {
      const webApp = window.Telegram.WebApp;
      webApp.colorScheme = "dark";
      for (const callback of webApp.__callbacks.themeChanged || []) callback();
    });
    await page.screenshot({ path: resolve(evidence, "dark-preview-dialog.png") });
    await page.evaluate(() => {
      const webApp = window.Telegram.WebApp;
      webApp.colorScheme = "light";
      for (const callback of webApp.__callbacks.themeChanged || []) callback();
    });
    await page.locator('[data-action="close-preview"]').click();
    assert.equal(await page.locator('[data-action="toggle-preview"]').evaluate((node) => node === document.activeElement), true);
    assert.ok((await editor.inputValue()).length > 100);
    await page.locator("#period-end").fill("07.11");
    const createdPayoutRefresh = ["/api/admin/payouts/39", "/api/admin/payouts/39/recipients"].map((path) =>
      page.waitForResponse((response) => new URL(response.url()).pathname === path));
    await page.locator('[data-action="create-payout"]').click();
    await page.locator("#create-success").waitFor({ state: "visible" });
    assert.match(
      await page.locator("#create-success").innerText(),
      /Выплата #39 создана/,
    );
    await Promise.all(createdPayoutRefresh);
    assert.equal(requestLog.filter(({ path, method }) =>
      path === "/api/admin/payouts" && method === "POST").length, 1);
    const payout39RequestsBeforeGo = requestLog.filter(
      ({ path, method }) =>
        (path === "/api/admin/payouts/39" ||
          path === "/api/admin/payouts/39/recipients") &&
        method === "GET",
    ).length;
    await page.locator('[data-action="go-selection"]').press("Enter");
    await page.waitForFunction(
      () =>
        document.querySelector(".nav-button.active")?.dataset.mobileView ===
        "users",
    );

    assert.equal(await page.locator('[data-mobile-view="users"]').evaluate((node) => document.activeElement === node), true);
    assert.equal(
      await page
        .locator('#create-success [data-action="go-selection"]')
        .getAttribute("data-payout-id"),
      "39",
    );
    assert.deepEqual(
      await page.evaluate(async () => {
        const { state } = await import("/miniapp/js/store.js");
        return [
          Number(state.selectedPayoutId),
          Number(state.selectedPayoutDetail?.payout?.id || 0),
        ];
      }),
      [39, 39],
    );
    assert.equal(
      requestLog.filter(
        ({ path, method }) =>
          (path === "/api/admin/payouts/39" ||
            path === "/api/admin/payouts/39/recipients") &&
          method === "GET",
      ).length,
      payout39RequestsBeforeGo,
    );

  });
});

test("Mini App payout selection", async () => {
  await withPayoutFixture(async ({ page, requestLog, delayNextRequest, openPayoutUsers, assertVisibleSelection, renameUser }) => {
    await openPayoutUsers(39);
    const initiallyDisabledSend = page.locator('[data-action="send-payout"]');
    assert.equal(await initiallyDisabledSend.isDisabled(), true);
    await initiallyDisabledSend.evaluate((button) =>
      button.dispatchEvent(new MouseEvent("click", { bubbles: true })),
    );
    assert.equal(await page.locator("#confirm-dialog").isVisible(), false);

    await page.locator("#users-search").fill("ФИО сохраняется");
    await page.locator('[data-user-row="901"]').waitFor();
    assert.equal(await page.locator("[data-user-row]").count(), 1);
    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('[data-mobile-view="users"]').click();
    assert.equal(
      await page.locator("#users-search").inputValue(),
      "ФИО сохраняется",
    );
    await page.locator("#users-search").fill("empty");
    await page.locator("#users-state").getByText(/не найдены/).waitFor();
    assert.match(await page.locator("#users-state").innerText(), /не найдены/);
    await page.locator("#users-search").fill("load-error");
    await page.locator("#users-state").getByText(/Не удалось загрузить пользователей/).waitFor();
    assert.match(
      await page.locator("#users-state").innerText(),
      /Не удалось загрузить пользователей/,
    );
    await page.locator("#users-search").fill("");
    await page.locator('[data-user-row="50"]').waitFor();
    assert.ok(
      requestLog.some(
        ({ path, search }) =>
          path.endsWith("/admin/users") && search === "ФИО сохраняется",
      ),
    );
    await page.locator('[data-action="load-more-users"]').click();
    await page.locator("input[data-user-id='100']").waitFor();
    assert.equal(await page.locator("input[data-user-id]").count(), 100);
    await page.locator('input[data-user-id="1"]').check();
    await page.locator('input[data-user-id="2"]').check();
    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('.payout-row[data-payout-id="40"]').click();
    await page.locator("#history-current-context .history-payout-actions").waitFor();
    for (const width of [320, 359, 390, 768, 1024]) {
      await page.setViewportSize({ width, height: 844 });
      const bounds = await page.locator("#history-current-context").evaluate((context) => {
        const rect = (selector) => {
          const box = context.querySelector(selector).getBoundingClientRect();
          return { left: box.left, right: box.right, top: box.top, bottom: box.bottom, height: box.height };
        };
        return {
          scrollWidth: document.documentElement.scrollWidth,
          viewportWidth: innerWidth,
          label: rect(":scope > span"),
          actions: rect(".history-payout-actions"),
          clear: rect('[data-action="clear-payout"]'),
          more: rect(".history-payout-menu summary"),
        };
      });
      assert.ok(bounds.scrollWidth <= bounds.viewportWidth, `horizontal overflow in payout actions at ${width}px`);
      assert.ok(bounds.clear.left >= bounds.actions.left - 1, `clear button outside its container at ${width}px`);
      assert.ok(bounds.more.right <= bounds.actions.right + 1, `more button outside its container at ${width}px`);
      assert.ok(bounds.clear.right <= bounds.more.left + 1, `payout buttons overlap at ${width}px`);
      assert.ok(Math.abs(bounds.clear.top - bounds.more.top) <= 1, `payout buttons not aligned at ${width}px`);
      assert.ok(Math.abs(bounds.clear.height - bounds.more.height) <= 1, `payout buttons have different heights at ${width}px`);
      assert.ok(bounds.clear.height >= 44, `payout button tap target too small at ${width}px`);
      if (width < 760) {
        assert.ok(bounds.actions.top >= bounds.label.bottom - 1, `payout actions overlap description at ${width}px`);
      } else {
        assert.ok(bounds.actions.left >= bounds.label.right - 1, `payout actions overlap description at ${width}px`);
      }
    }
    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator('[data-mobile-view="users"]').click();
    assert.equal(await page.locator("#selected-count").innerText(), "0 получателей");
    assert.equal(await page.locator("#selection-bar").isHidden(), true);
    await page.locator('input[data-user-id="2"]').check();
    await page.locator('input[data-user-id="3"]').check();
    await assertVisibleSelection([2, 3]);
    assert.equal(await page.locator('[data-user-row="1"] .user-group').innerText(), "Группа не указана");
    assert.equal(await page.locator('[data-user-row="2"] .user-group').innerText(), "Группа: М3О-207СВ-25");
    await page.locator("#users-group-filter").selectOption("1");
    await page.locator('[data-user-row="2"]').waitFor();
    await page.waitForFunction(() => document.querySelectorAll('[data-user-row="3"]').length === 0);
    assert.equal(await page.locator('[data-user-row="2"] input').isChecked(), true);
    assert.equal(await page.locator("#selected-count").innerText(), "2 получателя");
    assert.ok(requestLog.some((item) => item.path === "/api/admin/users" && item.studyGroupId === "1"));

    const staleGroupRequest = delayNextRequest("/api/admin/users");
    try {
      await Promise.all([
        page.waitForRequest((request) => {
          const { pathname, searchParams } = new URL(request.url());
          return pathname === "/api/admin/users" && searchParams.get("study_group_id") === "2";
        }),
        page.locator("#users-group-filter").selectOption("2"),
      ]);
      await page.locator("#users-group-filter").selectOption("1");
      await page.locator('[data-user-row="2"]').waitFor();
    } finally {
      staleGroupRequest.release();
    }
    await waitForResponseCheckpoint(page, staleGroupRequest.id);
    assert.equal(await page.locator("#users-group-filter").inputValue(), "1");
    assert.equal(await page.locator('[data-user-row="3"]').count(), 0);

    await page.locator("#users-group-filter").selectOption("2");
    await page.locator('[data-user-row="3"]').waitFor();
    assert.equal(await page.locator('[data-user-row="3"] input').isChecked(), true);
    await page.locator("#users-search").fill("Иван");
    await page.locator("#users-state").getByText(/не найдены/).waitFor();
    assert.equal(await page.locator("[data-user-row]").count(), 0);
    assert.ok(requestLog.some((item) => item.search === "Иван" && item.studyGroupId === "2"));
    await page.locator("#users-search").fill("");
    await page.locator('[data-user-row="3"]').waitFor();
    await page.locator("#users-group-filter").selectOption("");
    await page.locator('input[data-user-id="3"]').waitFor();
    await assertVisibleSelection([2, 3]);

    await page.setViewportSize({ width: 320, height: 640 });
    const narrowBar = await page.locator("#selection-bar").evaluate((bar) => {
      const rect = (element) => {
        const box = element.getBoundingClientRect();
        return { left: box.left, right: box.right, top: box.top, bottom: box.bottom };
      };
      return {
        container: rect(bar),
        clear: rect(bar.querySelector('[data-action="clear-selection"]')),
        send: rect(bar.querySelector('[data-action="send-payout"]')),
        viewportWidth: innerWidth,
        documentWidth: document.documentElement.scrollWidth,
      };
    });
    assert.ok(narrowBar.documentWidth <= narrowBar.viewportWidth, "horizontal overflow in narrow selection bar");
    for (const button of [narrowBar.clear, narrowBar.send]) {
      assert.ok(button.left >= narrowBar.container.left - 1 && button.right <= narrowBar.container.right + 1, "selection action outside bar");
      assert.ok(button.top >= narrowBar.container.top - 1 && button.bottom <= narrowBar.container.bottom + 1, "selection action vertically outside bar");
    }
    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('.payout-row[data-payout-id="39"]').click();
    await page.locator('[data-mobile-view="users"]').click();
    await assertVisibleSelection([1, 2]);
    const selectedCheckbox = page.locator('input[data-user-id="1"]');
    renameUser(1);
    await page.evaluate(() =>
      window.__adminEvents.dispatchEvent(
        new MessageEvent("users_changed", { data: "{}" }),
      ),
    );
    await page.waitForFunction(() =>
      document.querySelector('[data-user-row="1"] .user-name')?.textContent.startsWith("Новое ФИО"),
    );
    assert.equal(await selectedCheckbox.isChecked(), true);
    assert.equal(await selectedCheckbox.evaluate((checkbox) => checkbox === document.querySelector('input[data-user-id="1"]')), true);
    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('.payout-row[data-payout-id="40"]').click();
    await page.locator('[data-mobile-view="users"]').click();
    await assertVisibleSelection([2, 3]);
    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('.payout-row[data-payout-id="39"]').click();
    await page.locator('[data-mobile-view="users"]').click();
    await assertVisibleSelection([1, 2]);

    await page.setViewportSize({ width: 390, height: 420 });
    await page.locator("#users-search").focus();
    const keyboardLayout = await page.evaluate(() => ({
      navTop: document.querySelector(".bottom-nav").getBoundingClientRect().top,
      barBottom: document
        .querySelector("#selection-bar")
        .getBoundingClientRect().bottom,
      searchBottom: document
        .querySelector("#users-search")
        .getBoundingClientRect().bottom,
    }));
    assert.ok(keyboardLayout.barBottom <= keyboardLayout.navTop);
    assert.ok(keyboardLayout.searchBottom < keyboardLayout.navTop);
    await page.setViewportSize({ width: 390, height: 844 });

    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('.payout-row[data-payout-id="37"]').click();
    await page.locator('[data-mobile-view="users"]').click();
    assert.equal(
      await page.locator("input[data-user-id]").first().isEnabled(),
      true,
    );
    assert.equal(
      await page.locator("#selected-count").innerText(),
      "0 получателей",
    );
    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('.payout-row[data-payout-id="39"]').click();
    await page.locator('[data-mobile-view="users"]').click();
    assert.equal(
      await page.locator('input[data-user-id="1"]').isChecked(),
      true,
    );

  }, { existingDraft: true });
});

test("Mini App responsive lists and recipient details", async () => {
  await withPayoutFixture(async ({ page, originalDetails, delayNextRequest, eventStream, updateHistoricalRecipients, copyPhone, clipboard, waitForToast }) => {
    assert.equal(await page.locator("[data-mobile-view]").count(), 4);
    assert.deepEqual(
      (await page.locator("[data-mobile-view]").allTextContents()).map(
        (label) => label.trim(),
      ),
      ["Создать", "Выбор", "Получатели", "История"],
    );

    await page.locator('[data-mobile-view="users"]').click();
    await page.locator('[data-action="load-more-users"]').click();
    await page.locator('input[data-user-id="100"]').waitFor();
    for (const [width, height] of [
      [320, 640],
      [360, 780],
      [390, 844],
      [768, 1024],
      [1024, 768],
      [1440, 900],
    ]) {
      await page.setViewportSize({ width, height });
      await page.evaluate(() => window.scrollTo(0, 0));
      const navBounds = await page.locator(".bottom-nav").evaluate((nav) => {
        const rect = nav.getBoundingClientRect();
        return {
          top: rect.top,
          bottom: rect.bottom,
          headerBottom: document.querySelector(".app-header").getBoundingClientRect().bottom,
          workspaceTop: document.querySelector(".workspace").getBoundingClientRect().top,
          scrollY,
        };
      });
      assert.equal(navBounds.scrollY, 0);
      assert.ok(navBounds.top >= 0 && navBounds.bottom <= height, `navigation outside viewport at ${width}x${height}: ${JSON.stringify(navBounds)}`);
      if (width >= 760) {
        assert.ok(navBounds.top >= navBounds.headerBottom - 1, `navigation must follow header at ${width}px`);
        assert.ok(navBounds.bottom <= navBounds.workspaceTop + 1, `navigation must precede workspace at ${width}px`);
      }
      for (const tab of ["composer", "users", "recipients", "payouts"]) {
        await page.locator(`[data-mobile-view="${tab}"]`).click();
        assert.equal(
          await page.locator(`[data-screen="${tab}"]`).isVisible(),
          true,
        );
        assert.equal(
          await page.evaluate(
            () => document.documentElement.scrollWidth <= innerWidth,
          ),
          true,
          `horizontal overflow at ${width}px in ${tab}`,
        );
        assert.deepEqual(
          await page.evaluate(() => ({
            visibleHeadings: [...document.querySelectorAll("h1, .screen-heading")]
              .filter((heading) => heading.getClientRects().length)
              .map((heading) => heading.textContent.trim()),
            titleId: document.querySelector(`[data-screen="${document.querySelector(".nav-button.active").dataset.mobileView}"]`).getAttribute("aria-labelledby"),
          })),
          {
            visibleHeadings: [
              (await page.locator("#screen-title").innerText()).trim(),
            ],
            titleId: "screen-title",
          },
        );
      }
    }

    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('.payout-row[data-payout-id="38"]').click();
    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator("[data-expand-recipient='501']").click();
    assert.equal(await page.locator("[data-recipient-details='501'] .recipient-detail-name").count(), 0);
    assert.equal(await page.locator('[data-recipient-row="501"] .recipient-name').count(), 1);
    assert.equal(await page.locator('[data-recipient-row="501"] .badge').innerText(), "Готов к оплате");
    assert.equal(await page.locator("[data-expand-recipient='501']").getAttribute("aria-expanded"), "true", await page.locator("[data-recipient-row='501']").evaluate((node) => node.outerHTML));
    await page.locator("[data-filter='problems']").click();
    assert.equal(await page.locator("[data-recipient-row]").count(), 1);
    await page.locator("[data-filter='all']").click();
    assert.equal(await page.locator("[data-expand-recipient='501']").getAttribute("aria-expanded"), "true");
    assert.equal(await page.locator("[data-recipient-details='501']").evaluate((node) => node.classList.contains("hidden")), false, await page.locator("[data-recipient-row='501']").evaluate((node) => node.outerHTML));
    const retainedNodes = await page.evaluate(() => {
      window.__recipientNode501 = document.querySelector('[data-recipient-row="501"]');
      window.__recipientNode502 = document.querySelector('[data-recipient-row="502"]');
      window.__recipientNode503 = document.querySelector('[data-recipient-row="503"]');
      window.__recipientOrderBefore = [...document.querySelectorAll("[data-recipient-row]")].map((row) => row.dataset.recipientRow);
      return true;
    });
    assert.equal(retainedNodes, true);
    const cardDetails = page.locator("[data-recipient-details='501'] pre");
    assert.equal(await copyPhone.innerText(), "Копировать телефон");
    assert.equal(await cardDetails.textContent(), originalDetails);
    await copyPhone.click();
    await waitForToast("Номер телефона скопирован");
    assert.equal(await clipboard(), "+79110073893");
    assert.equal(await page.locator("[data-expand-recipient='501']").getAttribute("aria-expanded"), "true");

    const verifySnapshot = page.getByRole("button", { name: "Сверить реквизиты" });
    const checkMessage = page.locator("#snapshot-check-501");
    await verifySnapshot.click();
    await checkMessage.getByText("Версия совпала на момент сверки.", { exact: false }).waitFor();

    const unavailableSnapshot = delayNextRequest("/api/admin/payouts/38/recipients");
    unavailableSnapshot.release({ status: 503, detail: "Recipient refresh unavailable" });
    await verifySnapshot.click();
    await checkMessage.getByText("Актуальность не подтверждена.", { exact: false }).waitFor();

    const replacementDetails = "Банк Пример · +79000000011";
    updateHistoricalRecipients((recipients) => recipients.map((recipient) =>
      recipient.id === 501 ? {
        ...recipient,
        payment_snapshot_version: 2,
        payment_profile_snapshot: { raw_payment_details: replacementDetails },
      } : recipient,
    ));
    await verifySnapshot.click();
    await checkMessage.getByText("Реквизиты изменились после копирования.", { exact: false }).waitFor();
    assert.equal(await cardDetails.textContent(), replacementDetails);
    assert.equal(await clipboard(), "+79110073893");

    const notifySnapshotChange = () => {
      assert.ok(eventStream() && !eventStream().destroyed, "SSE fixture is connected");
      eventStream().write('event: payout_recipients_changed\ndata: {"payout_id":38}\n\n');
    };
    const replaceSnapshot = (text) => {
      updateHistoricalRecipients((recipients) => recipients.map((recipient) =>
        recipient.id === 501
          ? { ...recipient, payment_profile_snapshot: { raw_payment_details: text } }
          : recipient,
      ));
    };
    const newDetails = "9110073893 — ИНН, +79110000001";
    replaceSnapshot(newDetails);
    const pendingSnapshot = delayNextRequest("/api/admin/payouts/38/recipients");
    const refreshStarted = page.waitForRequest(
      (request) => new URL(request.url()).pathname === "/api/admin/payouts/38/recipients",
    );
    notifySnapshotChange();
    await refreshStarted;
    try {
      await copyPhone.click();
      await waitForToast("Актуальные реквизиты недоступны. Обновите выплату.");
      assert.equal(await clipboard(), "+79110073893");
      assert.equal(await cardDetails.textContent(), replacementDetails);
    } finally {
      pendingSnapshot.release();
    }
    await cardDetails.getByText(newDetails, { exact: true }).waitFor();
    await copyPhone.click();
    await waitForToast("Номер телефона скопирован");
    assert.equal(await clipboard(), "+79110000001");

    for (const [text, message] of [
      ["Карта: 0000 0000 0000 0000", "Телефон не найден"],
      ["ИНН\n9110073893", "Телефон не найден"],
      ["ИНН получателя:\n9110073893", "Телефон не найден"],
      ["ИНН (10 цифр): 9110073893", "Телефон не найден"],
      ["Сумма, руб.: 9110073893", "Телефон не найден"],
      ["9110073893 (ИНН организации)", "Телефон не найден"],
      ["ФИО: Тест Тестов\n+79110073893\n+79110000001", "Найдено несколько номеров. Выберите нужный вручную"],
      ["Моб. +79110073893, карта 0000 0000 0000 0000, +79110000001", "Найдено несколько номеров. Выберите нужный вручную"],
    ]) {
      replaceSnapshot(text);
      notifySnapshotChange();
      await cardDetails.getByText(text, { exact: true }).waitFor();
      await copyPhone.click();
      await waitForToast(message);
      assert.equal(await clipboard(), "+79110000001");
      assert.equal(await cardDetails.textContent(), text);
    }

    for (const text of [
      "ФИО: Тест Тестов\n+79110073893",
      "ФИО Тест Тестов\n+79110073893",
      "Тестовый банк · ФИО: Тест Тестов\n+79110073893",
    ]) {
      replaceSnapshot(text);
      notifySnapshotChange();
      await cardDetails.getByText(text, { exact: true }).waitFor();
      await page.evaluate(() => navigator.clipboard.writeText("test clipboard sentinel"));
      await copyPhone.click();
      await waitForToast("Номер телефона скопирован");
      assert.equal(await clipboard(), "+79110073893");
    }
    await page.evaluate(() => navigator.clipboard.writeText("+79110000001"));

    replaceSnapshot(originalDetails);
    notifySnapshotChange();
    await cardDetails.getByText(originalDetails, { exact: true }).waitFor();
    await page.evaluate(() => {
      Object.defineProperty(navigator.clipboard, "writeText", {
        configurable: true,
        value: async (value) => {
          window.__rejectedClipboardValue = value;
          throw new DOMException("Test clipboard denial", "NotAllowedError");
        },
      });
    });
    try {
      await copyPhone.click();
      await waitForToast("Не удалось скопировать. Выделите данные вручную.");
      assert.equal(await page.locator("#toast").getAttribute("class"), "toast toast-warning");
      assert.equal(await page.evaluate(() => window.__rejectedClipboardValue), "+79110073893");
      assert.equal(await clipboard(), "+79110000001");
    } finally {
      await page.evaluate(() => delete navigator.clipboard.writeText);
    }

    const setRecipientTheme = (scheme) => page.evaluate((colorScheme) => {
      const webApp = window.Telegram.WebApp;
      webApp.colorScheme = colorScheme;
      for (const callback of webApp.__callbacks.themeChanged || []) callback();
    }, scheme);
    await page.setViewportSize({ width: 320, height: 740 });
    for (const theme of ["light", "dark"]) {
      await setRecipientTheme(theme);
      await copyPhone.click();
      await waitForToast("Номер телефона скопирован");
      assert.equal(await clipboard(), "+79110073893");
      assert.equal(await page.locator("html").getAttribute("data-theme"), theme);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      await page.screenshot({ path: resolve(evidence, `copy-phone-${theme}-320.png`) });
    }
    await setRecipientTheme("light");
    await page.setViewportSize({ width: 390, height: 844 });
    await copyPhone.focus();
    await page.evaluate(() => window.scrollTo(0, 80));
    updateHistoricalRecipients((recipients) => recipients
      .filter((recipient) => recipient.id !== 729)
      .map((recipient) =>
        recipient.id === 502 ? { ...recipient, status: "paid" } : recipient,
      ));
    await page.evaluate(() =>
      window.__adminEvents.dispatchEvent(
        new MessageEvent("payout_recipients_changed", {
          data: JSON.stringify({ payout_id: 38 }),
        }),
      ),
    );
    await page.waitForFunction(
      () =>
        document.querySelector('[data-recipient-row="502"] .badge')
          ?.textContent === "Выплачено",
    );
    assert.equal(
      await page.locator("[data-filter='all']").getAttribute("aria-pressed"),
      "true",
    );
    assert.equal(
      await page.evaluate(() => document.querySelector('[data-recipient-row="501"]') === window.__recipientNode501),
      true,
    );
    assert.equal(
      await page.evaluate(() => document.querySelector('[data-recipient-row="503"]') === window.__recipientNode503),
      true,
    );
    assert.equal(
      await page.evaluate(() => document.querySelector('[data-recipient-row="502"]') === window.__recipientNode502),
      true,
    );
    assert.equal(await page.locator('[data-recipient-row="729"]').count(), 0);
    assert.deepEqual(
      await page.locator("#recipient-summary .stat strong").allTextContents(),
      ["32", "1", "2", "0"],
    );
    assert.ok(
      (await page.locator("[data-recipient-row]").evaluateAll((rows) => rows.map((row) => row.dataset.recipientRow).indexOf("502"))) >
        (await page.evaluate(() => window.__recipientOrderBefore.indexOf("502"))),
    );
    assert.equal(
      await page.locator('[data-copy-recipient="501"]').evaluate((element) => element === document.activeElement),
      true,
    );
    assert.equal(
      await page
        .locator("[data-expand-recipient='501']")
        .getAttribute("aria-expanded"),
      "true",
    );
    assert.ok(Math.abs((await page.evaluate(() => window.scrollY)) - 80) < 4);

  });
});

test("Mini App send and payment confirmation", async (t) => {
  await withPayoutFixture(async ({ page, payouts, requestLog, delayNextRequest, openPayoutUsers, assertVisibleSelection, copyPhone, clipboard, waitForToast, updateHistoricalRecipients, getHistoricalRecipients, setPayout40Recipients, resetSentRecipients, sendCalls, sentUserIds, markPaidCalls, failedPayoutDetails, failMarkPaid }) => {
    await openPayoutUsers(40);
    await page.locator('input[data-user-id="2"]').check();
    await page.locator('input[data-user-id="3"]').check();
    await openPayoutUsers(39);
    await page.locator('input[data-user-id="1"]').check();
    await page.locator('input[data-user-id="2"]').check();
    const sendButton = page.locator('[data-action="send-payout"]');
    assert.equal(await sendButton.innerText(), "Разослать");
    assert.equal(await sendButton.getAttribute("aria-describedby"), "selected-count");
    await sendButton.click();
    const sendDialog = page.locator("#confirm-dialog");
    await sendDialog.waitFor({ state: "visible" });
    assert.equal(await page.locator("#dialog-title").innerText(), "\u041f\u043e\u0434\u0442\u0432\u0435\u0440\u0434\u0438\u0442\u044c \u0440\u0430\u0441\u0441\u044b\u043b\u043a\u0443");
    assert.equal(await page.locator("#dialog-content").innerText(), "\u0412\u044b\u043f\u043b\u0430\u0442\u0430: #39\n\u041f\u0435\u0440\u0438\u043e\u0434: 01.11 \u2013 07.11\n\u041f\u043e\u043b\u0443\u0447\u0430\u0442\u0435\u043b\u0435\u0439: 2");
    assert.equal(await page.locator("#dialog-warning").isVisible(), false);
    assert.equal(await page.locator(".dialog-close").isVisible(), false);
    assert.equal(await page.locator("#dialog-confirm").innerText(), "\u0420\u0430\u0437\u043e\u0441\u043b\u0430\u0442\u044c 2 \u043f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u0442\u0435\u043b\u044f\u043c");
    await page.screenshot({ path: resolve(evidence, "light-broadcast-confirm.png") });
    await page.evaluate(() => {
      const webApp = window.Telegram.WebApp;
      webApp.colorScheme = "dark";
      for (const callback of webApp.__callbacks.themeChanged || []) callback();
    });
    await page.screenshot({ path: resolve(evidence, "dark-broadcast-confirm.png") });
    await page.evaluate(() => {
      const webApp = window.Telegram.WebApp;
      webApp.colorScheme = "light";
      for (const callback of webApp.__callbacks.themeChanged || []) callback();
    });
    assert.equal(
      await page
        .locator(".dialog-actions [data-dialog-cancel]")
        .evaluate((element) => element === document.activeElement),
      true,
    );
    await page.keyboard.press("Escape");
    assert.equal(await sendDialog.isVisible(), false);
    assert.equal(
      await sendButton.evaluate(
        (element) => element === document.activeElement,
      ),
      true,
    );
    await sendButton.click();
    const pendingSend = delayNextRequest("/api/admin/payouts/39/send-selected-v2");
    try {
      await Promise.all([
        page.waitForRequest((request) =>
          new URL(request.url()).pathname === "/api/admin/payouts/39/send-selected-v2"),
        page.locator("#dialog-confirm").dblclick(),
      ]);
    } finally {
      pendingSend.release();
    }
    await page.waitForFunction(async () => {
      const { state } = await import("/miniapp/js/store.js");
      return !state.loading.sendPayout && state.selectedPayoutDetail?.payout?.status === "sent";
    });
    assert.equal(sendCalls(), 1);
    assert.deepEqual(sentUserIds[0], [1, 2]);

    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('.payout-row[data-payout-id="38"]').click();
    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator("[data-expand-recipient='501']").click();
    await page.locator('[data-action="mark-paid"]').click();
    assert.equal(
      await page.locator("#dialog-title").innerText(),
      "Отметить выполненный перевод?",
    );
    assert.match(
      await page.locator("#dialog-content").innerText(),
      /Александр Фамилия[\s\S]*#38 · 01\.11 – 07\.11/,
    );
    await page.locator("#dialog-confirm").click();
    await page.waitForFunction(
      () =>
        document.querySelector('[data-recipient-row="501"] .badge')
          ?.textContent === "Выплачено",
    );
    assert.equal(markPaidCalls(), 1);

    const selectPayout = async (id) => {
      const requestStarted = page.waitForRequest(
        (request) =>
          new URL(request.url()).pathname === `/api/admin/payouts/${id}`,
      );
      await page.locator('[data-mobile-view="payouts"]').click();
      await page.locator(`.payout-row[data-payout-id="${id}"]`).click();
      await requestStarted;
    };
    const waitForPayoutContext = (id) =>
      page.waitForFunction(
        (payoutId) =>
          document
            .querySelector("#recipients-context")
            ?.textContent.includes(`Текущая: #${payoutId} ·`),
        id,
      );
    const readPayoutState = () =>
      page.evaluate(async () => {
        const { state } = await import("/miniapp/js/store.js");
        return {
          selectedPayoutId: Number(state.selectedPayoutId),
          detailPayoutId: Number(state.selectedPayoutDetail?.payout?.id || 0),
          recipientIds: state.recipients.map((recipient) => Number(recipient.id)),
          selectedUsers: [...state.selectedUsers].sort((a, b) => a - b),
          selectedUsersByPayout40: [
            ...(state.selectedUsersByPayout.get(40) || new Set()),
          ].sort((a, b) => a - b),
          selectedUsersByPayout41: [
            ...(state.selectedUsersByPayout.get(41) || new Set()),
          ].sort((a, b) => a - b),
          activeMobileView: state.activeMobileView,
          visibleUserChecks: [...document.querySelectorAll("input[data-user-id]")]
            .filter((checkbox) => checkbox.checked)
            .map((checkbox) => Number(checkbox.dataset.userId))
            .sort((a, b) => a - b),
          visibleSelectedRows: [...document.querySelectorAll("[data-user-row]")]
            .filter((row) => row.classList.contains("selected"))
            .map((row) => Number(row.dataset.userRow))
            .sort((a, b) => a - b),
          markPaidErrorIds: Object.keys(state.recipientOperationError).map(Number),
          markPaidLoading: state.loading.markPaid,
          loadingRecipientId: state.loadingRecipientId,
        };
      });

    // A stale failure after a successful selection must not replace current state or toast.
    const staleFailure = delayNextRequest("/api/admin/payouts/38");
    await selectPayout(38);
    await selectPayout(40);
    await waitForPayoutContext(40);
    const toastBeforeStaleFailure = await page.locator("#toast").innerText();
    const staleFailureResponse = page.waitForResponse(
      (response) => new URL(response.url()).pathname === "/api/admin/payouts/38",
    );
    staleFailure.release({ status: 503, detail: "stale failure" });
    await staleFailureResponse;
    await waitForResponseCheckpoint(page, staleFailure.id);
    assert.match(await page.locator("#recipients-context").innerText(), /Текущая: #40/);
    assert.equal(await page.locator("#toast").innerText(), toastBeforeStaleFailure);
    assert.doesNotMatch(await page.locator("#toast").getAttribute("class"), /toast-error/);

    // A stale success must stop before requesting recipients or updating the current payout.
    const staleSuccess = delayNextRequest("/api/admin/payouts/40");
    const recipients40Before = requestLog.filter(
      ({ path }) => path === "/api/admin/payouts/40/recipients",
    ).length;
    await selectPayout(40);
    await selectPayout(38);
    await waitForPayoutContext(38);
    const staleSuccessResponse = page.waitForResponse(
      (response) => new URL(response.url()).pathname === "/api/admin/payouts/40",
    );
    staleSuccess.release();
    await staleSuccessResponse;
    await waitForResponseCheckpoint(page, staleSuccess.id);
    assert.match(await page.locator("#recipients-context").innerText(), /Текущая: #38/);
    assert.equal(
      requestLog.filter(({ path }) => path === "/api/admin/payouts/40/recipients").length,
      recipients40Before,
    );

    // The previous request finishing while the new request is pending cannot clear its loading state.
    const oldWhileNewLoading = delayNextRequest("/api/admin/payouts/38");
    await selectPayout(38);
    const newPayoutLoading = delayNextRequest("/api/admin/payouts/40");
    await selectPayout(40);
    assert.equal(await page.locator("[data-copy-recipient]").count(), 0);
    const oldLoadingResponse = page.waitForResponse(
      (response) => new URL(response.url()).pathname === "/api/admin/payouts/38",
    );
    oldWhileNewLoading.release({ status: 503, detail: "old request failed" });
    await oldLoadingResponse;
    await waitForResponseCheckpoint(page, oldWhileNewLoading.id);
    assert.match(await page.locator("#recipients-state").innerText(), /Загрузка получателей/);
    const newLoadingResponse = page.waitForResponse(
      (response) => new URL(response.url()).pathname === "/api/admin/payouts/40",
    );
    newPayoutLoading.release();
    await newLoadingResponse;
    await waitForPayoutContext(40);

    // Errors belonging to the selected payout remain visible.
    const currentFailure = delayNextRequest("/api/admin/payouts/40");
    await selectPayout(40);
    const currentFailureResponse = page.waitForResponse(
      (response) => new URL(response.url()).pathname === "/api/admin/payouts/40",
    );
    currentFailure.release({ status: 503, detail: "current payout unavailable" });
    await currentFailureResponse;
    await page.waitForFunction(() =>
      document.querySelector("#toast")?.classList.contains("toast-error"),
    );
    assert.match(await page.locator("#toast").innerText(), /Приложение временно недоступно/);
    assert.match(await page.locator("#recipients-state").innerText(), /Приложение временно недоступно/);

    // SSE refreshes the selected payout, while an older payout response is still pending.
    const staleForSse = delayNextRequest("/api/admin/payouts/38");
    await selectPayout(38);
    await selectPayout(40);
    await waitForPayoutContext(40);
    setPayout40Recipients([
      {
        id: 940,
        user_id: 9,
        full_name: "SSE актуальный получатель",
        status: "pending",
        payment_profile_snapshot: { phone: "9110000002", reply: "9110073893" },
      },
    ]);
    await page.evaluate(() =>
      window.__adminEvents.dispatchEvent(
        new MessageEvent("payout_recipients_changed", {
          data: JSON.stringify({ payout_id: 40 }),
        }),
      ),
    );
    await page.waitForFunction(() =>
      [...document.querySelectorAll("[data-recipient-row]")].some((row) =>
        row.textContent.includes("SSE актуальный получатель"),
      ),
    );
    const staleForSseResponse = page.waitForResponse(
      (response) => new URL(response.url()).pathname === "/api/admin/payouts/38",
    );
    staleForSse.release({ status: 503, detail: "stale SSE race" });
    await staleForSseResponse;
    await waitForResponseCheckpoint(page, staleForSse.id);
    assert.match(await page.locator("#recipients-context").innerText(), /Текущая: #40/);
    assert.equal(await page.locator('[data-recipient-row="940"]').count(), 1);
    assert.equal(await page.locator("#recipients-state").innerText(), "");
    await page.locator('[data-mobile-view="recipients"]').click();
    assert.equal(await copyPhone.count(), 0);
    await page.locator('[data-expand-recipient="940"]').click();
    await page.locator('[data-copy-recipient="940"]').click();
    await waitForToast("Номер телефона скопирован");
    assert.equal(await clipboard(), "+79110000002");

    // Failed send for #39 is reported when that payout is opened again and leaves #40's selection intact.
    payouts.find((payout) => payout.id === 39).status = "draft";
    resetSentRecipients();
    await selectPayout(39);
    await page.locator('[data-mobile-view="users"]').click();
    await page.locator('input[data-user-id="1"]').check();
    await page.locator('input[data-user-id="2"]').check();
    const failedSend = delayNextRequest("/api/admin/payouts/39/send-selected-v2");
    const failedSendStarted = page.waitForRequest(
      (request) =>
        request.method() === "POST" &&
        new URL(request.url()).pathname === "/api/admin/payouts/39/send-selected-v2",
    );
    await page.locator('[data-action="send-payout"]').click();
    await page.locator("#dialog-confirm").click();
    await failedSendStarted;
    await page.keyboard.press("Escape");
    await selectPayout(40);
    await waitForPayoutContext(40);
    await page.locator('[data-mobile-view="users"]').click();
    await assertVisibleSelection([2, 3, 9]);
    const failedSendResponse = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname === "/api/admin/payouts/39/send-selected-v2",
    );
    failedSend.release({ status: 503, detail: "send failed" });
    await failedSendResponse;
    await page.waitForFunction(async () => !(await import("/miniapp/js/store.js")).state.loading.sendPayout);
    assert.ok(await page.locator("#toast").isHidden());
    assert.match(await page.locator("#recipients-context").innerText(), /Текущая: #40/);
    assert.equal(await page.locator('[data-recipient-row="940"]').count(), 1);
    assert.equal(await page.locator('input[data-user-id="9"]').isDisabled(), true);
    assert.deepEqual((await readPayoutState()).selectedUsers, [2, 3]);
    assert.equal((await readPayoutState()).selectedPayoutId, 40);
    assert.equal((await readPayoutState()).detailPayoutId, 40);
    assert.deepEqual((await readPayoutState()).recipientIds, [940]);
    assert.equal(sendCalls(), 2);

    // A late successful send updates #39's history but not #40's recipients or selection.
    await selectPayout(39);
    await page.locator('[data-mobile-view="users"]').click();
    await assertVisibleSelection([1, 2]);
    await page.locator("#toast").getByText(/Сервер не подтвердил запуск рассылки для выплаты #39/).waitFor();
    const successfulSend = delayNextRequest("/api/admin/payouts/39/send-selected-v2");
    const successfulSendStarted = page.waitForRequest(
      (request) =>
        request.method() === "POST" &&
        new URL(request.url()).pathname === "/api/admin/payouts/39/send-selected-v2",
    );
    await page.getByRole("button", { name: "Повторить запрос", exact: true }).click();
    await successfulSendStarted;
    await page.keyboard.press("Escape");
    await selectPayout(40);
    await waitForPayoutContext(40);
    await page.locator('[data-mobile-view="users"]').click();
    await assertVisibleSelection([2, 3, 9]);
    const successfulSendResponse = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname === "/api/admin/payouts/39/send-selected-v2",
    );
    successfulSend.release();
    await successfulSendResponse;
    await page.waitForFunction(async () => !(await import("/miniapp/js/store.js")).state.loading.sendPayout);
    assert.ok(await page.locator("#toast").isHidden());
    assert.match(await page.locator("#recipients-context").innerText(), /Текущая: #40/);
    assert.equal(await page.locator('[data-recipient-row="940"]').count(), 1);
    assert.deepEqual(await page.locator("#recipient-summary .stat strong").allTextContents(), ["1", "0", "0", "0"]);
    assert.deepEqual((await readPayoutState()).selectedUsers, [2, 3]);
    assert.deepEqual((await readPayoutState()).selectedUsersByPayout40, [2, 3]);
    assert.deepEqual((await readPayoutState()).recipientIds, [940]);
    assert.equal((await readPayoutState()).detailPayoutId, 40);
    assert.equal(payouts.find((payout) => payout.id === 39).status, "sent");
    assert.equal(sendCalls(), 3);
    assert.deepEqual(sentUserIds.slice(-2), [[1, 2], [1, 2]]);
    await selectPayout(39);
    await page.locator('[data-mobile-view="users"]').click();
    await waitForToast("Рассылка для выплаты #39 запущена.");

    // Late payment success for #38 keeps #40 visible and does not optimistically change status.
    updateHistoricalRecipients((recipients) => recipients.map((recipient) =>
      recipient.id === 501
        ? { ...recipient, status: "payment_received" }
        : recipient,
    ));
    await selectPayout(38);
    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator("[data-expand-recipient='501']").click();
    await page.locator('[data-action="mark-paid"]').click();
    const latePaymentSuccess = delayNextRequest(
      "/api/admin/payouts/38/recipients/501/mark-paid",
    );
    const paymentSuccessStarted = page.waitForRequest(
      (request) =>
        request.method() === "POST" &&
        new URL(request.url()).pathname ===
          "/api/admin/payouts/38/recipients/501/mark-paid",
    );
    await page.locator("#dialog-confirm").click();
    await paymentSuccessStarted;
    assert.equal(
      await page.locator('[data-recipient-row="501"] .badge').innerText(),
      "\u0413\u043e\u0442\u043e\u0432 \u043a \u043e\u043f\u043b\u0430\u0442\u0435",
    );
    await page.keyboard.press("Escape");
    await selectPayout(40);
    await waitForPayoutContext(40);
    const paymentSuccessResponse = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname ===
          "/api/admin/payouts/38/recipients/501/mark-paid",
    );
    latePaymentSuccess.release();
    await paymentSuccessResponse;
    await page.waitForFunction(() =>
      document.querySelector("#toast")?.textContent.includes("в выплате #38 отмечена"),
    );
    assert.match(await page.locator("#recipients-context").innerText(), /Текущая: #40/);
    assert.deepEqual((await readPayoutState()).recipientIds, [940]);
    assert.deepEqual((await readPayoutState()).selectedUsers, [2, 3]);
    assert.equal((await readPayoutState()).detailPayoutId, 40);
    assert.equal(getHistoricalRecipients().find((recipient) => recipient.id === 501).status, "paid");
    assert.equal((await readPayoutState()).markPaidErrorIds.includes(501), false);

    // A late payment error is attributed to #38 without adding an error to #40's recipient state.
    updateHistoricalRecipients((recipients) => recipients.map((recipient) =>
      recipient.id === 501
        ? { ...recipient, status: "payment_received" }
        : recipient,
    ));
    await selectPayout(38);
    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator("[data-expand-recipient='501']").click();
    await page.locator('[data-action="mark-paid"]').click();
    const latePaymentFailure = delayNextRequest(
      "/api/admin/payouts/38/recipients/501/mark-paid",
    );
    const paymentFailureStarted = page.waitForRequest(
      (request) =>
        request.method() === "POST" &&
        new URL(request.url()).pathname ===
          "/api/admin/payouts/38/recipients/501/mark-paid",
    );
    await page.locator("#dialog-confirm").click();
    await paymentFailureStarted;
    await page.keyboard.press("Escape");
    await selectPayout(40);
    await waitForPayoutContext(40);
    const paymentFailureResponse = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname ===
          "/api/admin/payouts/38/recipients/501/mark-paid",
    );
    latePaymentFailure.release({ status: 503, detail: "payment failed" });
    await paymentFailureResponse;
    await page.waitForFunction(() =>
      document.querySelector("#toast")?.textContent.includes("Не удалось подтвердить отметку оплаты в выплате #38"),
    );
    assert.doesNotMatch(await page.locator("#toast").innerText(), /выплате #40/);
    assert.deepEqual((await readPayoutState()).recipientIds, [940]);
    assert.deepEqual((await readPayoutState()).selectedUsers, [2, 3]);
    assert.equal((await readPayoutState()).detailPayoutId, 40);
    assert.equal((await readPayoutState()).markPaidErrorIds.includes(501), false);
    assert.equal((await readPayoutState()).markPaidLoading, false);
    assert.equal((await readPayoutState()).loadingRecipientId, null);
    assert.equal(markPaidCalls(), 3);

    // An old #38 refresh cannot occupy the scheduler after a quick #38 → #40 → #38 switch.
    await selectPayout(38);
    await waitForPayoutContext(38);
    const oldScheduled38 = delayNextRequest("/api/admin/payouts/38");
    const oldRequestStarted = page.waitForRequest(
      (request) =>
        new URL(request.url()).pathname === "/api/admin/payouts/38",
    );
    await page.evaluate(() =>
      window.__adminEvents.dispatchEvent(
        new MessageEvent("payout_recipients_changed", {
          data: JSON.stringify({ payout_id: 38 }),
        }),
      ),
    );
    await oldRequestStarted;
    await selectPayout(40);
    await selectPayout(38);
    await waitForPayoutContext(38);
    const detailRequestsBeforeSse = requestLog.filter(
      ({ path, method }) => path === "/api/admin/payouts/38" && method === "GET",
    ).length;
    updateHistoricalRecipients((recipients) => recipients.map((recipient) =>
      recipient.id === 501
        ? { ...recipient, full_name: "Получатель обновлён по SSE", status: "paid" }
        : recipient,
    ));
    const sseRefresh = delayNextRequest("/api/admin/payouts/38");
    const firstSseRefresh = page.waitForRequest(
      (request) =>
        new URL(request.url()).pathname === "/api/admin/payouts/38",
    );
    await page.evaluate(() =>
      window.__adminEvents.dispatchEvent(
        new MessageEvent("payout_recipients_changed", {
          data: JSON.stringify({ payout_id: 38 }),
        }),
      ),
    );
    await firstSseRefresh;
    const secondSseRefresh = page.waitForRequest(
      (request) =>
        new URL(request.url()).pathname === "/api/admin/payouts/38",
    );
    await page.evaluate(() =>
      window.__adminEvents.dispatchEvent(
        new MessageEvent("payout_recipients_changed", {
          data: JSON.stringify({ payout_id: 38 }),
        }),
      ),
    );
    const sseRefreshResponse = page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname === "/api/admin/payouts/38",
    );
    sseRefresh.release();
    await sseRefreshResponse;
    await secondSseRefresh;
    await page.waitForFunction(() =>
      document.querySelector('[data-recipient-row="501"] .recipient-name')
        ?.textContent.includes("Получатель обновлён по SSE"),
    );
    const oldRefreshResponse = page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname === "/api/admin/payouts/38",
    );
    oldScheduled38.release({ status: 503, detail: "obsolete refresh" });
    await oldRefreshResponse;
    await waitForResponseCheckpoint(page, oldScheduled38.id);
    assert.ok(
      requestLog.filter(
        ({ path, method }) => path === "/api/admin/payouts/38" && method === "GET",
      ).length >= detailRequestsBeforeSse + 2,
    );
    assert.equal(await page.locator("#recipients-state").innerText(), "");
    assert.match(await page.locator('[data-recipient-row="501"] .badge').innerText(), /Выплачено/);
    assert.deepEqual((await readPayoutState()).recipientIds[0], 501);
    assert.equal(sendCalls(), 3);
    assert.equal(markPaidCalls(), 3);

    // A late create response adds history without replacing the payout selected meanwhile.
    await page.locator('[data-mobile-view="composer"]').click();
    await page.locator("#period-start").fill("15.11");
    await page.locator("#period-end").fill("21.11");
    const delayedCreate = delayNextRequest("/api/admin/payouts");
    const createStarted = page.waitForRequest(
      (request) =>
        request.method() === "POST" &&
        new URL(request.url()).pathname === "/api/admin/payouts",
    );
    await page.locator('[data-action="create-payout"]').click();
    await createStarted;
    await selectPayout(40);
    await waitForPayoutContext(40);
    const createResponse = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname === "/api/admin/payouts",
    );
    delayedCreate.release();
    await createResponse;
    await page.waitForFunction(() =>
      document.querySelector("#toast")?.textContent.includes("Выплата #41 создана"),
    );
    assert.match(await page.locator("#recipients-context").innerText(), /Текущая: #40/);
    assert.deepEqual((await readPayoutState()).selectedUsers, [2, 3]);
    assert.equal((await readPayoutState()).selectedPayoutId, 40);
    assert.equal((await readPayoutState()).detailPayoutId, 40);
    assert.equal(payouts.some((payout) => payout.id === 41), true);
    assert.equal(
      requestLog.filter(
        ({ path, method }) => path === "/api/admin/payouts" && method === "POST",
      ).length,
      1,
    );

    // The created payout CTA selects its explicit target, and a failed or repeated
    // activation never opens the current payout under the created payout's label.
    await page.locator('[data-mobile-view="composer"]').click();
    const createdPayoutAction = page.locator(
      '#create-success [data-action="go-selection"]',
    );
    assert.equal(await createdPayoutAction.getAttribute("data-payout-id"), "41");
    failedPayoutDetails.add(41);
    const detailRequestsBeforeFailure = requestLog.filter(
      ({ path, method }) => path === "/api/admin/payouts/41" && method === "GET",
    ).length;
    await createdPayoutAction.dblclick();
    await page.waitForFunction(() =>
      document
        .querySelector("#toast")
        ?.textContent.includes("Не удалось загрузить выплату #41"),
    );
    assert.equal(
      requestLog.filter(
        ({ path, method }) => path === "/api/admin/payouts/41" && method === "GET",
      ).length,
      detailRequestsBeforeFailure + 1,
    );
    await waitForPayoutContext(40);
    assert.equal((await readPayoutState()).selectedPayoutId, 40);
    assert.equal((await readPayoutState()).detailPayoutId, 40);
    assert.deepEqual((await readPayoutState()).selectedUsers, [2, 3]);
    assert.equal((await readPayoutState()).activeMobileView, "composer");

    failedPayoutDetails.delete(41);
    const detailRequestBeforeSuccess = requestLog.filter(
      ({ path, method }) => path === "/api/admin/payouts/41" && method === "GET",
    ).length;
    const recipientsRequestBeforeSuccess = requestLog.filter(
      ({ path, method }) =>
        path === "/api/admin/payouts/41/recipients" && method === "GET",
    ).length;
    await createdPayoutAction.click();
    await page.waitForFunction(
      () =>
        document.querySelector(".nav-button.active")?.dataset.mobileView ===
        "users",
    );
    const createdSelectionState = await readPayoutState();
    assert.equal(createdSelectionState.selectedPayoutId, 41);
    assert.equal(createdSelectionState.detailPayoutId, 41);
    assert.equal(createdSelectionState.activeMobileView, "users");
    assert.deepEqual(createdSelectionState.selectedUsers, []);
    assert.deepEqual(createdSelectionState.selectedUsersByPayout41, []);
    assert.deepEqual(createdSelectionState.visibleUserChecks, []);
    assert.deepEqual(createdSelectionState.visibleSelectedRows, []);
    assert.equal(
      requestLog.filter(
        ({ path, method }) => path === "/api/admin/payouts/41" && method === "GET",
      ).length,
      detailRequestBeforeSuccess + 1,
    );
    assert.equal(
      requestLog.filter(
        ({ path, method }) =>
          path === "/api/admin/payouts/41/recipients" && method === "GET",
      ).length,
      recipientsRequestBeforeSuccess + 1,
    );
    assert.match(await page.locator("#selection-payout-context").innerText(), /#41/);
    assert.match(await page.locator("#recipients-context").innerText(), /#41/);

    await page.locator('[data-mobile-view="payouts"]').click();
    const delayedClearRefresh = delayNextRequest("/api/admin/payouts/41");
    const delayedClearStarted = page.waitForRequest(
      (request) => new URL(request.url()).pathname === "/api/admin/payouts/41",
    );
    await page.evaluate(() => window.__adminEvents.dispatchEvent(
      new MessageEvent("payout_changed", { data: JSON.stringify({ payout_id: 41 }) }),
    ));
    await delayedClearStarted;
    await page.locator('[data-action="clear-payout"]').click();
    assert.equal((await readPayoutState()).selectedPayoutId, 0);
    assert.equal(await page.locator("#recipients-state").innerText(), "Открыть историю");
    assert.equal(await page.locator("#recipient-summary").isVisible(), false);
    assert.equal(await page.locator("#recipient-filters").isVisible(), false);
    assert.equal(await page.locator("#recipients-list").isVisible(), false);
    delayedClearRefresh.release();
    await waitForResponseCheckpoint(page, delayedClearRefresh.id);
    await page.evaluate(() => window.__adminEvents.dispatchEvent(
      new MessageEvent("payout_recipients_changed", { data: JSON.stringify({ payout_id: 41 }) }),
    ));
    assert.equal((await readPayoutState()).selectedPayoutId, 0);
    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator('#recipients-state [data-action="open-history"]').click();
    assert.equal(await page.locator('.nav-button.active').getAttribute("data-mobile-view"), "payouts");

    updateHistoricalRecipients((recipients) => recipients.map((recipient) => recipient.id === 501
      ? { ...recipient, status: "payment_received", payment_snapshot_version: 1, payment_snapshot_updated_at: null }
      : recipient));
    await selectPayout(38);
    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator('[data-recipient-row="501"]').waitFor();
    await page.locator("[data-expand-recipient='501']").click();

    const closedPayout = payouts.find((payout) => payout.id === 38);
    await page.locator('[data-action="mark-paid"]').click();
    closedPayout.status = "completed";
    closedPayout.workflow_state = "closed";
    await page.evaluate(() => window.__adminEvents.dispatchEvent(
      new MessageEvent("payout_changed", { data: JSON.stringify({ payout_id: 38 }) }),
    ));
    await page.waitForFunction(() =>
      document.querySelector("#recipients-context")?.textContent.includes("Закрыта") &&
      !document.querySelector('[data-recipient-row="501"] [data-action="mark-paid"]'),
    );
    await page.locator("#dialog-confirm").click();
    await page.locator("#confirm-dialog").waitFor({ state: "hidden" });
    assert.equal(markPaidCalls(), 3);
    assert.match(await page.locator("#toast").innerText(), /Выплата закрыта/);

    closedPayout.status = "sent";
    closedPayout.workflow_state = "ready_for_payment";
    await page.evaluate(() => window.__adminEvents.dispatchEvent(
      new MessageEvent("payout_changed", { data: JSON.stringify({ payout_id: 38 }) }),
    ));
    await page.locator('[data-action="mark-paid"]').waitFor();
    const lateClose = delayNextRequest("/api/admin/payouts/38/recipients/501/mark-paid");
    const closePost = page.waitForRequest((request) =>
      request.method() === "POST" && new URL(request.url()).pathname === "/api/admin/payouts/38/recipients/501/mark-paid",
    );
    await page.locator('[data-action="mark-paid"]').click();
    await page.locator("#dialog-confirm").click();
    await closePost;
    closedPayout.status = "completed";
    closedPayout.workflow_state = "closed";
    lateClose.release({ status: 409, detail: "payout_closed" });
    await page.waitForFunction(() =>
      document.querySelector("#recipients-context")?.textContent.includes("Закрыта") &&
      document.querySelector('[data-recipient-row="501"]')?.textContent.includes("Выплата закрыта"),
    );
    assert.equal(markPaidCalls(), 4);
    assert.equal(await page.locator('[data-recipient-row="501"] [data-action="mark-paid"]').count(), 0);
    assert.doesNotMatch(await page.locator('[data-recipient-row="501"]').innerText(), /Реквизиты изменились/);

    closedPayout.status = "sent";
    closedPayout.workflow_state = "ready_for_payment";
    await page.evaluate(() => window.__adminEvents.dispatchEvent(
      new MessageEvent("payout_changed", { data: JSON.stringify({ payout_id: 38 }) }),
    ));
    await page.locator('[data-action="mark-paid"]').waitFor();
    failMarkPaid();
    await page.locator('[data-action="mark-paid"]').click();
    await page.locator("#dialog-confirm").click();
    await page.waitForFunction(() => document.querySelector("[data-recipient-details='501']")?.textContent.includes("Updated details"));
    assert.ok(requestLog.filter((request) => request.path === "/api/admin/payouts/38/recipients" && request.method === "GET").length >= 2);
    await page.waitForFunction(() => document.querySelector('[data-recipient-row="501"] .field-error')?.textContent.includes("Реквизиты изменились"));
    assert.equal(await page.locator('[data-recipient-row="501"] .badge').innerText(), "Готов к оплате");
    assert.match(await page.locator("[data-recipient-details='501']").innerText(), /Updated details/);
    assert.match(await page.locator('[data-recipient-row="501"] .field-error').innerText(), /Сверьте уже выполненный перевод.*Не переводите повторно/);
    assert.match(await page.locator("[data-recipient-details='501']").innerText(), /Реквизиты обновлены/);
    assert.equal(await page.locator("[data-expand-recipient='501']").getAttribute("aria-expanded"), "true");
    assert.equal(markPaidCalls(), 5);
    failMarkPaid({ refresh: true });
    const failedRefreshResponse = page.waitForResponse((response) => response.status() === 503 && new URL(response.url()).pathname === "/api/admin/payouts/38/recipients");
    await page.locator('[data-action="mark-paid"]').click();
    await page.locator("#dialog-confirm").click();
    await failedRefreshResponse;
    await page.waitForFunction(() => document.querySelector('[data-recipient-row="501"] .field-error') !== null);
    assert.equal(await page.locator('[data-recipient-row="501"] [data-action="mark-paid"]').count(), 0);
    const beforeStaleCopy = await clipboard();
    await copyPhone.click();
    await waitForToast("Актуальные реквизиты недоступны. Обновите выплату.");
    assert.equal(await clipboard(), beforeStaleCopy);
    assert.equal(markPaidCalls(), 6);
    await selectPayout(37);
    await selectPayout(38);
    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator("[data-expand-recipient='501']").click();
    await page.locator('[data-action="mark-paid"]').click();
    await page.locator("#dialog-confirm").click();
    await page.waitForFunction(async () => { const { state } = await import("/miniapp/js/store.js"); return state.recipients.find((recipient) => recipient.id === 501)?.status === "paid"; });
    assert.equal(requestLog.filter((request) => request.path.endsWith("/mark-paid") && request.method === "POST").at(-1).body.expected_snapshot_version, 2);
    updateHistoricalRecipients((recipients) => recipients.map((recipient) => recipient.id === 501 ? { ...recipient, status: "payment_received" } : recipient));
    await selectPayout(38);
    await page.locator('[data-mobile-view="recipients"]').click();
    if (await page.locator("[data-expand-recipient='501']").getAttribute("aria-expanded") !== "true") await page.locator("[data-expand-recipient='501']").click();
    failMarkPaid();
    await page.locator('[data-action="mark-paid"]').waitFor();
    const delayedConflict = delayNextRequest("/api/admin/payouts/38/recipients/501/mark-paid");
    const conflictStarted = page.waitForRequest((request) => request.method() === "POST" && new URL(request.url()).pathname === "/api/admin/payouts/38/recipients/501/mark-paid");
    await page.locator('[data-action="mark-paid"]').click();
    await page.locator("#dialog-confirm").click();
    await conflictStarted;
    await page.keyboard.press("Escape");
    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('.payout-row[data-payout-id="40"]').click();
    delayedConflict.release();
    await page.waitForFunction(() => document.querySelector("#recipients-context")?.textContent.includes("#40"));
    await page.waitForFunction(async () => { const { state } = await import("/miniapp/js/store.js"); return !state.loading.markPaid; });
    assert.equal((await readPayoutState()).selectedPayoutId, 40);
    assert.equal((await readPayoutState()).detailPayoutId, 40);
    assert.equal((await readPayoutState()).markPaidErrorIds.includes(501), false);
    assert.equal((await readPayoutState()).loadingRecipientId, null);
    payouts.find((payout) => payout.id === 40).workflow_state = "no_active_recipients";
    await page.evaluate(() => window.__adminEvents.dispatchEvent(
      new MessageEvent("payout_changed", { data: JSON.stringify({ payout_id: 40 }) }),
    ));
    await page.waitForFunction(async () => {
      const { state } = await import("/miniapp/js/store.js");
      const row = document.querySelector('.payout-row[data-payout-id="40"]');
      return state.payouts.find((payout) => payout.id === 40)?.workflow_state === "no_active_recipients" &&
        row?.innerText.includes(String.fromCodePoint(1053, 1077, 1090, 32, 1072, 1082, 1090, 1080, 1074, 1085, 1099, 1093, 32, 1087, 1086, 1083, 1091, 1095, 1072, 1090, 1077, 1083, 1077, 1081));
    });
    await page.evaluate(async () => {
      const { clearNotification } = await import("/miniapp/js/store.js");
      clearNotification();
    });

    await mkdir(evidence, { recursive: true });
    for (const theme of ["light", "dark"]) {
      await page.evaluate((scheme) => {
        const webApp = window.Telegram.WebApp;
        webApp.colorScheme = scheme;
        for (const callback of webApp.__callbacks.themeChanged || [])
          callback();
      }, theme);
      for (const [width, height] of [
        [320, 740],
        [360, 800],
        [390, 844],
        [768, 900],
        [1024, 768],
        [1440, 900],
      ]) {
        await page.setViewportSize({ width, height });
        await page.evaluate(() => window.scrollTo(0, 0));
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
        for (const tab of ["composer", "users", "recipients", "payouts"]) {
          await page.locator(`[data-mobile-view="${tab}"]`).click();
          await page.screenshot({
            path: resolve(evidence, `${theme}-${width}-${tab}.png`),
          });
        }
      }
    }
    assert.equal(sendCalls(), 3);
    assert.equal(markPaidCalls(), 8);
    t.diagnostic(`Mobile, tablet, and desktop light/dark screenshots saved to ${evidence}`);
  }, { existingDraft: true });
});

test("Mini App payout hide and status conflict", async () => {
  await withPayoutFixture(async ({ page, payouts, waitForToast }) => {
    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('.payout-row[data-payout-id="37"]').click();
    const payoutToHide = payouts.find((payout) => payout.id === 37);
    const historyMenu = page.locator('[data-payout-history-menu="37"]');
    const more = historyMenu.locator("summary");
    const hide = historyMenu.locator('[data-action="delete-payout"]');
    const confirmDialog = page.locator("#confirm-dialog");
    const confirmHide = confirmDialog.locator("#dialog-confirm");
    const hideRequests = [];
    await page.route(/\/api\/admin\/payouts\/37\?expected_status=/, async (route) => {
      if (route.request().method() !== "DELETE") return route.fallback();
      const expectedStatus = new URL(route.request().url()).searchParams.get("expected_status");
      hideRequests.push([route.request().method(), expectedStatus]);
      if (expectedStatus !== payoutToHide.status) {
        return route.fulfill({ status: 409, json: { detail: "payout_status_changed" } });
      }
      payouts.splice(payouts.indexOf(payoutToHide), 1);
      return route.fulfill({ status: 204 });
    });
    await more.waitFor();
    assert.equal(await hide.isVisible(), false);
    await more.press("Enter");
    await hide.waitFor();
    assert.equal(await hide.innerText(), "Отменить и скрыть");
    await hide.press("Escape");
    assert.equal(await more.evaluate((node) => node === document.activeElement), true);
    assert.equal(await hide.isVisible(), false);

    await more.click();
    await hide.click();
    assert.equal(await confirmHide.innerText(), "Отменить и скрыть");
    assert.match(await confirmDialog.locator("#dialog-content").innerText(), /#37.*25.10.*31.10/);
    const cancelHide = confirmDialog.getByRole("button", { name: "Назад", exact: true });
    assert.equal(await cancelHide.evaluate((node) => node === document.activeElement), true);
    await page.keyboard.press("Enter");
    await confirmDialog.waitFor({ state: "hidden" });
    await page.waitForFunction(() => document.activeElement?.matches('[data-payout-history-menu="37"] summary'));
    assert.deepEqual(hideRequests, []);

    await more.click();
    await hide.click();
    payoutToHide.status = "completed";
    payoutToHide.workflow_state = "closed";
    await confirmHide.click();
    await confirmDialog.waitFor({ state: "hidden" });
    await waitForToast("Статус выплаты изменился. Проверьте её в истории и подтвердите действие заново.");
    await page.waitForFunction(() => document.activeElement?.matches('[data-payout-history-menu="37"] summary'));
    assert.deepEqual(hideRequests, [["DELETE", "sent"]]);
    await historyMenu.getByRole("button", { name: "Скрыть из истории", includeHidden: true }).waitFor({ state: "attached" });
    await more.click();
    await hide.click();
    assert.equal(await confirmDialog.getByRole("button", { name: "Отмена", exact: true }).isVisible(), true);
    await confirmHide.click();
    await confirmDialog.waitFor({ state: "hidden" });
    await page.locator('.payout-row[data-payout-id="37"]').waitFor({ state: "hidden" });
    await page.waitForFunction(() => document.activeElement?.dataset.mobileView === "payouts");
    assert.deepEqual(hideRequests, [["DELETE", "sent"], ["DELETE", "completed"]]);
  });
});

test("A late payment success does not replace access denial", async () => {
  await withPayoutFixture(async ({ page, openPayoutUsers, delayNextRequest }) => {
    await openPayoutUsers(38);
    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator('[data-expand-recipient="501"]').click();
    await page.locator('[data-action="mark-paid"]').click();
    const endpoint = "/api/admin/payouts/38/recipients/501/mark-paid";
    const pending = delayNextRequest(endpoint);
    const started = page.waitForRequest((request) =>
      request.method() === "POST" && new URL(request.url()).pathname === endpoint,
    );
    try {
      await page.locator("#dialog-confirm").click();
      await started;
      await page.route("**/api/admin/payouts/38", (route) =>
        route.fulfill({ status: 403, json: { detail: "admin only" } }),
        { times: 1 },
      );
      await page.evaluate(async () => {
        const { api } = await import("/miniapp/js/api.js");
        try { await api("/admin/payouts/38"); } catch (error) { if (error.status !== 403) throw error; }
      });
      const toast = page.locator("#toast");
      assert.match(await toast.textContent(), /Недостаточно прав/);
      pending.release();
      await page.waitForFunction(async () => {
        const { state } = await import("/miniapp/js/store.js");
        return !state.loading.markPaid;
      });
      const value = await toast.textContent();
      assert.match(value, /Недостаточно прав/);
      assert.doesNotMatch(value, /#38/);
    } finally {
      pending.release();
    }
  });
});

test("A superseded payment verification does not contradict a confirmed paid status", async () => {
  await withPayoutFixture(async ({ page, openPayoutUsers, delayNextRequest, updateHistoricalRecipients }) => {
    await openPayoutUsers(38);
    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator('[data-expand-recipient="501"]').click();
    await page.locator('[data-action="mark-paid"]').click();
    const endpoint = "/api/admin/payouts/38/recipients/501/mark-paid";
    const pending = delayNextRequest(endpoint);
    const started = page.waitForRequest((request) =>
      request.method() === "POST" && new URL(request.url()).pathname === endpoint,
    );
    let reconciliation;
    try {
      await page.locator("#dialog-confirm").click();
      await started;
      reconciliation = delayNextRequest("/api/admin/payouts/38");
      const reconciliationStarted = page.waitForRequest((request) =>
        request.method() === "GET" && new URL(request.url()).pathname === "/api/admin/payouts/38",
      );
      pending.release({ status: 503, detail: "response lost" });
      await reconciliationStarted;
      updateHistoricalRecipients((recipients) => recipients.map((recipient) =>
        recipient.id === 501 ? { ...recipient, status: "paid" } : recipient,
      ));
      const refreshed = await page.evaluate(async () => {
        const { refreshSelectedPayout } = await import("/miniapp/js/api.js");
        return await refreshSelectedPayout({ silent: true });
      });
      assert.equal(refreshed, true);
      assert.match(await page.locator('[data-recipient-row="501"] .badge').textContent(), /Выплачено/);
      reconciliation.release();
      await page.waitForFunction(async () => {
        const { state } = await import("/miniapp/js/store.js");
        return !state.loading.markPaid;
      });
      const value = await page.locator("#toast").textContent();
      assert.doesNotMatch(value, /Сервер не подтвердил отметку оплаты/);
    } finally {
      pending.release();
      reconciliation?.release();
    }
  });
});

test("Draft creation with a lost response requires a successful history read before retry", async () => {
  await withPayoutFixture(async ({ page, payouts }) => {
    const attempts = [];
    let refuseHistory = true;
    await page.route(/\/api\/admin\/payouts(?:\?|$)/, (route) => {
      const request = route.request();
      if (request.method() === "GET") {
        if (attempts.length && refuseHistory) return route.fulfill({ status: 503, json: {} });
        return route.fallback();
      }
      attempts.push({ key: request.headers()["idempotency-key"], body: request.postData() });
      if (attempts.length === 1) {
        payouts.unshift({ id: 41, status: "draft", ...request.postDataJSON() });
        return route.abort("connectionreset");
      }
      return route.fulfill({ json: payouts[0] });
    });

    await page.setViewportSize({ width: 320, height: 844 });
    const create = page.locator('[data-action="create-payout"]');
    const history = page.getByRole("button", { name: "Проверить историю выплат" });
    await page.locator("#period-start").fill("01.11");
    await page.locator("#period-end").fill("07.11");
    await create.press("Enter");
    await page.waitForFunction(() => document.activeElement?.id === "create-check-history");
    assert.equal(await create.getAttribute("aria-disabled"), "true");
    assert.equal(await page.getByRole("button", { name: "Начать новую выплату" }).isDisabled(), true);
    if (process.env.BROWSER_EVIDENCE_DIR) {
      await mkdir(evidence, { recursive: true });
      await page.screenshot({ path: resolve(evidence, "create-history-check-keyboard-320.png") });
    }
    const refused = page.waitForResponse((response) =>
      response.request().method() === "GET" && response.url().includes("/api/admin/payouts?") &&
      response.status() === 503);
    await page.keyboard.press("Enter");
    await refused;
    await page.locator('[data-screen="payouts"]').waitFor();
    assert.equal(attempts.length, 1);

    await page.locator('[data-mobile-view="composer"]').click();
    assert.equal(await create.getAttribute("aria-disabled"), "true");
    refuseHistory = false;
    await history.press("Enter");
    await page.locator('.payout-row[data-payout-id="41"]').waitFor();
    await page.locator('[data-mobile-view="composer"]').click();
    await create.press("Enter");
    await page.locator("#create-success").waitFor();
    assert.deepEqual(attempts, [attempts[0], attempts[0]]);
  });
});

test("Superseded payment verification retains the warning when the latest snapshot is unpaid", async () => {
  await withPayoutFixture(async ({ page, openPayoutUsers, delayNextRequest, updateHistoricalRecipients }) => {
    await openPayoutUsers(38);
    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator('[data-expand-recipient="501"]').click();
    await page.locator('[data-action="mark-paid"]').click();
    const endpoint = "/api/admin/payouts/38/recipients/501/mark-paid";
    const pending = delayNextRequest(endpoint);
    const started = page.waitForRequest((request) =>
      request.method() === "POST" && new URL(request.url()).pathname === endpoint,
    );
    let reconciliation;
    try {
      await page.locator("#dialog-confirm").click();
      await started;
      reconciliation = delayNextRequest("/api/admin/payouts/38");
      const reconciliationStarted = page.waitForRequest((request) =>
        request.method() === "GET" && new URL(request.url()).pathname === "/api/admin/payouts/38",
      );
      pending.release({ status: 503, detail: "response lost" });
      await reconciliationStarted;
      updateHistoricalRecipients((recipients) => recipients.map((recipient) =>
        recipient.id === 501 ? { ...recipient, status: "payment_received" } : recipient,
      ));
      const refreshed = await page.evaluate(async () => {
        const { refreshSelectedPayout } = await import("/miniapp/js/api.js");
        return await refreshSelectedPayout({ silent: true });
      });
      assert.equal(refreshed, true);
      assert.match(await page.locator('[data-recipient-row="501"] .badge').textContent(), /Готов к оплате/);
      reconciliation.release();
      await page.waitForFunction(async () => {
        const { state } = await import("/miniapp/js/store.js");
        return !state.loading.markPaid;
      });
      const row = page.locator('[data-recipient-row="501"]');
      await row.getByText(/Не переводите повторно/).waitFor();
      assert.equal(await row.locator('[data-action="mark-paid"]').isEnabled(), true);
      updateHistoricalRecipients((recipients) => recipients.map((recipient) =>
        recipient.id === 501 ? { ...recipient, status: "paid" } : recipient,
      ));
      await page.evaluate(async () => {
        const { refreshSelectedPayout } = await import("/miniapp/js/api.js");
        await refreshSelectedPayout({ silent: true });
      });
      assert.match(await row.locator(".badge").textContent(), /Выплачено/);
      assert.doesNotMatch(await row.textContent(), /Не переводите повторно/);
    } finally {
      pending.release();
      reconciliation?.release();
    }
  });
});

test("Mini App payout flow across widths and themes", async () => {
  await withPayoutFixture(async ({ page, openPayoutUsers, requestLog }) => {
    const dir = process.env.PAYOUT_113_EVIDENCE || process.env.BROWSER_EVIDENCE_DIR;
    const nav = (view) => page.locator(`[data-mobile-view="${view}"]`);
    const name = "ТЕСТОВАЯ-УЧЕБНАЯ-ГРУППА-".repeat(4) + "42";
    await page.route("**/api/admin/study-groups", (route) =>
      route.fulfill({ json: [{ id: 1, code: name }] }),
    );
    await page.evaluate(async () => {
      const { loadStudyGroups } = await import("/miniapp/js/api.js");
      await loadStudyGroups();
    });
    const composer = page.locator('[data-action="create-payout"]');
    const start = page.locator("#period-start");
    const end = page.locator("#period-end");
    const success = page.locator("#create-success");
    const primary = success.locator('[data-action="go-selection"]');
    const capture = async (label, run) => {
      for (const width of [320, 390, 768, 1280]) {
        await page.setViewportSize({ width, height: 900 });
        for (const theme of ["light", "dark"]) {
          await page.evaluate((theme) => {
            const app = window.Telegram.WebApp;
            app.colorScheme = theme;
            for (const callback of app.__callbacks.themeChanged || []) callback();
            window.scrollTo(0, 0);
          }, theme);
          assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${label}: overflow at ${width}px`);
          await run?.(width);
          if (dir) await page.screenshot({ path: resolve(dir, `${label}-${width}-${theme}.png`) });
        }
      }
    };
    if (dir) await mkdir(dir, { recursive: true });

    for (const view of ["users", "recipients"]) {
      await nav(view).click();
      const action = page.locator(`[data-screen="${view}"]`).getByRole("button", { name: "Открыть историю" });
      await capture(`empty-${view}`, async () => assert.ok(await action.isVisible(), view));
      await action.press("Enter");
      assert.ok(await nav("payouts").evaluate((node) => document.activeElement === node), "history focus");
    }
    await nav("composer").click();
    await start.fill("31.04");
    await composer.click();
    await capture("invalid-dates", async () => {
      assert.ok((await page.locator("#period-start-error").textContent()).includes("Такой даты нет"), "impossible date");
      assert.ok((await page.locator("#period-end-error").textContent()).includes("окончания"), "required date");
    });
    await start.fill("15.11");
    await end.fill("21.11");
    await page.locator("#message-before").fill("Тестовая выплата за период");
    await page.locator("#message-after").fill(".\n\nПроверьте реквизиты.");
    await capture("editor", async () => {
      assert.ok(await page.locator("#payout-validation").isHidden());
      assert.ok(await page.locator("#message-after").evaluate((node) => parseFloat(getComputedStyle(node).textIndent) > 0),
        "punctuation is placed beside the period");
    });

    await composer.press("Enter");
    await success.waitFor();
    await capture("created", async () => {
      assert.ok(await primary.textContent() === "Выбрать получателей", "created payout primary label");
      assert.ok(await primary.evaluate((node) => node.classList.contains("button-primary")), "primary style");
      assert.ok(await composer.isHidden(), "create button must be absent");
      assert.ok(await page.locator("#toast").isHidden(), "duplicate success toast");
    });
    await primary.press("Enter");
    assert.equal(await primary.getAttribute("data-payout-id"), "39");
    assert.match(await page.locator("#selection-payout-context").textContent(), /#39/);
    assert.equal(requestLog.filter(({ path, method }) => path === "/api/admin/payouts" && method === "POST").length, 1);

    await openPayoutUsers(38);
    const group = page.locator("#users-group-filter");
    await group.selectOption("1");
    const disclosure = page.locator("#selected-study-group summary");
    await disclosure.press("Enter");
    await capture("group", async () => {
      assert.ok(await group.evaluate((node) => node.getBoundingClientRect().height === 46 &&
        document.querySelector(".search-field").getBoundingClientRect().height === 46), "search and filter height");
      const fullName = page.locator("#selected-study-group-name");
      assert.ok(await fullName.isVisible());
      assert.equal(await fullName.textContent(), name);
    });

    await page.evaluate(async () => {
      const { setToast } = await import("/miniapp/js/store.js");
      const { renderApp } = await import("/miniapp/js/render-app.js");
      setToast("Сообщение для прежней выплаты #38", "error");
      renderApp();
    });
    await nav("payouts").click();
    await page.locator('.payout-row[data-payout-id="40"]').click();
    await page.waitForFunction(() => document.querySelector("#history-current-context")?.textContent.includes("#40"));
    await capture("switched-payout", async () => assert.ok(await page.locator("#toast").isHidden(), "old payout toast"));
  });
});

test("Payout notifications stay visible after actions on scrolled screens", async () => {
  await withPayoutFixture(async ({
    page, openPayoutUsers, failedPayoutDetails, updateHistoricalRecipients, copyPhone, waitForToast,
  }) => {
    await page.setViewportSize({ width: 320, height: 480 });
    const assertVisibleToast = async (control) => {
      const geometry = await control.evaluate((element) => {
        const toast = document.querySelector("#toast").getBoundingClientRect();
        const button = element.getBoundingClientRect();
        return {
          scroll: scrollY,
          visible: toast.top >= 0 && toast.bottom <= innerHeight,
          clearsAction: toast.bottom <= button.top,
          focused: document.activeElement === element,
        };
      });
      assert.ok(geometry.scroll > 0);
      assert.ok(geometry.visible, "notification must be inside the viewport");
      assert.ok(geometry.clearsAction, "notification must leave the triggering control visible");
      assert.ok(geometry.focused);
    };

    await page.locator("#period-start").fill("15.11");
    await page.locator("#period-end").fill("21.11");
    await page.locator("#message-before").fill("Тестовая строка.\n".repeat(25));
    await page.locator("#message-after").fill(".\n" + "Тестовая строка.\n".repeat(25));
    await page.locator('[data-action="create-payout"]').press("Enter");
    await page.locator("#create-success").waitFor();
    updateHistoricalRecipients(([first, ...others]) => [
      ...others.map((recipient) => ({ ...recipient, status: "payment_received" })), first,
    ]);
    await openPayoutUsers(38);
    await page.locator('[data-mobile-view="composer"]').click();
    failedPayoutDetails.add(39);
    const action = page.getByRole("button", { name: "Выбрать получателей" });
    await action.scrollIntoViewIfNeeded();
    await action.press("Enter");
    await page.locator("#toast").getByText(/Не удалось загрузить выплату #39/).waitFor();
    await assertVisibleToast(action);
    await page.evaluate(() => window.scrollTo(0, 0));
    assert.ok(await page.locator("#toast").evaluate((toast) =>
      toast.getBoundingClientRect().top >= document.querySelector(".app-header").getBoundingClientRect().bottom,
    ));

    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator('[data-expand-recipient="501"]').click();
    await copyPhone.scrollIntoViewIfNeeded();
    await copyPhone.press("Enter");
    await waitForToast("Номер телефона скопирован");
    await assertVisibleToast(copyPhone);

    await page.locator('[data-mobile-view="composer"]').click();
    await page.route("**/api/admin/payouts/39", (route) =>
      route.fulfill({ status: 403, json: { detail: "admin only" } }),
    );
    await action.press("Enter");
    await waitForToast("Недостаточно прав администратора. Проверьте доступ и откройте Mini App заново.");
    assert.ok(await page.locator("#create-success").isHidden());
    assert.ok(await page.locator('[data-screen="users"]').isHidden());
  });
});


test("A sticky clipboard warning moves clear of the focused control as the page scrolls", async () => {
  await withPayoutFixture(async ({ page, openPayoutUsers, copyPhone, waitForToast }) => {
    await page.setViewportSize({ width: 320, height: 480 });
    await openPayoutUsers(38);
    await page.locator('[data-mobile-view="recipients"]').click();
    await page.locator('[data-expand-recipient="501"]').click();
    await page.evaluate(() => {
      navigator.clipboard.writeText = () => Promise.reject(new Error("synthetic clipboard unavailable"));
    });
    await copyPhone.focus();
    await copyPhone.evaluate((button) => window.scrollBy(0, button.getBoundingClientRect().top - 12));
    const buttonTop = await copyPhone.evaluate((button) => button.getBoundingClientRect().top);
    assert.ok(buttonTop >= 0 && buttonTop <= 20);
    await page.keyboard.press("Enter");
    await waitForToast("Не удалось скопировать. Выделите данные вручную.");
    await page.waitForFunction(() => {
      const button = document.activeElement;
      const toast = document.querySelector("#toast").getBoundingClientRect();
      return button.dataset.copyRecipient === "501" && toast.top > button.getBoundingClientRect().bottom
        && toast.bottom <= innerHeight;
    });
    const finalButtonTop = await copyPhone.evaluate((button) => button.getBoundingClientRect().top);
    assert.ok(Math.abs(finalButtonTop - buttonTop) <= 1);
    assert.ok(await page.evaluate(() => scrollY > 150));

    await page.evaluate(() => window.scrollBy(0, -180));
    await page.waitForFunction(() => document.querySelector("#toast").getBoundingClientRect().top === 8);
    await page.evaluate(() => window.scrollBy(0, 180));
    await page.waitForFunction(() => document.querySelector("#toast").getBoundingClientRect().top > 55);
    await page.locator('[data-mobile-view="recipients"]').focus();
    await page.waitForFunction(() => document.querySelector("#toast").getBoundingClientRect().top === 8);
  });
});
