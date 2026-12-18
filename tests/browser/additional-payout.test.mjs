import assert from "node:assert/strict";
import { mkdir, readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { extname, resolve, sep } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const root = fileURLToPath(new URL("../../frontend", import.meta.url));
const mime = { ".html": "text/html", ".css": "text/css", ".js": "text/javascript" };
const payout = (id, status) => ({
  id, status, workflow_state: status, period_label: "01.03–14.03",
});
const user = (id) => ({ id, full_name: `Участник ${id}`, telegram_id: 80000 + id });
const recipient = (id, status) => ({
  id: 100 + id, user_id: id, full_name: user(id).full_name, status,
  payment_snapshot_version: status === "payment_received" ? 3 : 0,
});

function barrier() {
  let signal;
  let resume;
  return {
    entered: new Promise((resolve) => { signal = resolve; }),
    hold: async () => {
      signal();
      await new Promise((resolve) => { resume = resolve; });
    },
    release: () => resume(),
  };
}

async function withApp(theme, scenario) {
  const fixtures = new Map([
    [71, {
      payout: payout(71, "partially_failed"),
      recipients: [recipient(1, "paid"), recipient(3, "payment_received"), recipient(4, "failed")],
    }],
    [72, { payout: payout(72, "sent"), recipients: [] }],
  ]);
  const server = createServer(async (req, res) => {
    const url = new URL(req.url, "http://localhost");
    const file = resolve(root, url.pathname.replace(/^\/miniapp\/?/, "") || "index.html");
    if (!file.startsWith(root + sep)) return res.writeHead(403).end();
    try {
      const body = await readFile(file);
      res.writeHead(200, { "Content-Type": mime[extname(file)] || "application/octet-stream" }).end(body);
    } catch {
      res.writeHead(404).end();
    }
  });
  const browser = await chromium.launch();
  try {
    await new Promise((done) => server.listen(0, "127.0.0.1", done));
    const page = await browser.newPage({ viewport: { width: 320, height: 740 } });
    page.setDefaultTimeout(5000);
    const errors = [];
    const unexpected = [];
    const sent = [];
    const paid = [];
    let nextSend;
    let nextDetail;
    page.on("pageerror", (error) => errors.push(error.message));
    await page.addInitScript((colorScheme) => {
      window.Telegram = {
        WebApp: { initData: "test-admin", colorScheme, themeParams: {}, ready() {}, expand() {}, onEvent() {} },
      };
      window.EventSource = class extends EventTarget {
        static CLOSED = 2;
        readyState = 1;
        constructor() { super(); window.testEvents = this; }
        close() { this.readyState = 2; }
      };
    }, theme);
    await page.route("https://telegram.org/**", (route) => route.abort());
    await page.route("**/api/**", async (route) => {
      const { pathname, searchParams } = new URL(route.request().url());
      const method = route.request().method();
      const json = (body, status = 200) => route.fulfill({ json: body, status });
      const base = [
        ["/api/admin/study-groups", []],
        ["/api/admin/me", { telegram_user_id: 123, role: "owner", is_admin: true }],
        ["/api/admin/events-token", { expires_in: 300 }],
        ["/api/admin/conversations/summary", { unread_count: 0 }],
      ];
      for (const [path, body] of base) if (pathname === path) return json(body);
      if (pathname === "/api/admin/users") {
        const offset = Number(searchParams.get("offset") || 0);
        const search = searchParams.get("search");
        const items = search ? [user(1), user(2), user(3), user(4), user(5), user(6)].filter(
          (entry) => entry.full_name.includes(search),
        ) : offset ? [user(3), user(4), user(5), user(6)] : [user(1), user(2)];
        return json({ items, offset, has_more: !search && !offset });
      }
      if (pathname === "/api/admin/payouts") {
        if (method === "POST") {
          const created = payout(73, "draft");
          fixtures.set(created.id, { payout: created, recipients: [] });
          return json(created, 201);
        }
        return json([...fixtures.values()].map((item) => item.payout));
      }
      const match = pathname.match(/^\/api\/admin\/payouts\/(\d+)(.*)$/);
      const id = Number(match?.[1]);
      const fixture = fixtures.get(id);
      if (fixture && method === "GET" && !match[2]) {
        const override = nextDetail;
        nextDetail = undefined;
        return override ? override(route, fixture) : json(fixture);
      }
      if (fixture && method === "POST" && match[2] === "/send-additional") {
        const { user_ids: ids } = route.request().postDataJSON();
        sent.push({ id, ids });
        const commit = () => {
          const added = ids.filter((uid) => !fixture.recipients.some((row) => row.user_id === uid));
          fixture.recipients.push(...added.map((uid) => recipient(uid, "pending")));
          if (added.length) fixture.payout = payout(id, "sending");
          return {
            ...fixture, detail: { payout: fixture.payout }, added_count: added.length, added_user_ids: added,
            already_present_user_ids: ids.filter((uid) => !added.includes(uid)),
          };
        };
        const override = nextSend;
        nextSend = undefined;
        return override ? override(route, fixture, commit) : json(commit());
      }
      if (fixture && method === "POST" && match[2] === "/recipients/103/mark-paid") {
        paid.push(route.request().postDataJSON());
        const row = fixture.recipients.find((row) => row.id === 103);
        row.status = "paid";
        return json(row);
      }
      unexpected.push(`${method} ${pathname}`);
      return json({}, 501);
    });
    await page.goto(`http://127.0.0.1:${server.address().port}/miniapp/`);
    await page.waitForFunction(() => window.testEvents);
    const tab = async (target) => page.locator(`[data-mobile-view="${target}"]`).click();
    const choose = async (id) => {
      await tab("payouts");
      await page.locator(`[data-payout-id="${id}"]`).click();
      await page.locator("#history-current-context").getByText(new RegExp(`Текущая: #${id}`)).waitFor();
      await tab("users");
    };
    const emit = async (id) => page.evaluate((payoutId) => {
      window.testEvents.dispatchEvent(new MessageEvent("payout_recipients_changed", {
        data: JSON.stringify({ payout_id: payoutId }),
      }));
    }, id);
    await scenario({
      page, tab, choose, emit, fixtures, sent, paid,
      sendOverride: (override) => { nextSend = override; },
      detailOverride: (override) => { nextDetail = override; },
    });
    assert.deepEqual(unexpected, []);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
    if (server.listening) await new Promise((done) => server.close(done));
  }
}

const checkbox = (page, id) => page.locator(`input[data-user-id="${id}"]`);
const sendButton = (page) => page.locator('[data-action="send-payout"]');
const confirm = (page) => page.locator("#dialog-confirm");

for (const theme of ["light", "dark"]) {
  test(`additional payout keeps its period, prior payments and full membership at 320px in ${theme}`, async () => {
    await withApp(theme, async ({ page, tab, choose, emit, fixtures, sent, paid, sendOverride }) => {
      await choose(71);
      assert.equal(await checkbox(page, 1).isDisabled(), true);
      assert.match(await page.locator('[data-user-row="1"]').innerText(), /Уже в выплате/);
      await page.locator('[data-action="load-more-users"]').click();
      await checkbox(page, 5).waitFor();
      assert.equal(await checkbox(page, 3).isDisabled(), true);
      assert.equal(await checkbox(page, 4).isDisabled(), true);
      await page.locator("#users-search").fill("Участник 3");
      await page.waitForFunction(() => document.querySelectorAll("input[data-user-id]").length === 1);
      assert.equal(await checkbox(page, 3).isDisabled(), true);
      await page.locator("#users-search").fill("");
      await checkbox(page, 2).waitFor();
      await page.locator('[data-action="load-more-users"]').click();
      await checkbox(page, 5).waitFor();
      await checkbox(page, 2).check();
      await checkbox(page, 5).check();
      assert.equal(await sendButton(page).innerText(), "Дорассылать 2 получателям");
      const geometry = await page.locator("#selection-bar").evaluate((bar) => {
        const send = bar.querySelector('[data-action="send-payout"]').getBoundingClientRect();
        const text = document.createRange();
        text.selectNodeContents(bar.querySelector("#selected-count"));
        const lines = [...text.getClientRects()];
        return {
          lines: lines.length,
          overlaps: lines.filter((line) => line.right > send.left && line.left < send.right &&
            line.bottom > send.top && line.top < send.bottom).map((line) => line.toJSON()),
          send: send.toJSON(),
        };
      });
      assert.ok(geometry.lines > 0);
      assert.deepEqual(geometry.overlaps, [], `Selection count must not overlap the send button: ${JSON.stringify(geometry)}`);
      if (process.env.BROWSER_EVIDENCE_DIR) {
        const dir = process.env.BROWSER_EVIDENCE_DIR;
        await mkdir(dir, { recursive: true });
        await page.screenshot({ path: resolve(dir, `additional-payout-bar-320-${theme}.png`) });
      }
      await sendButton(page).click();
      await page.getByText("Подтвердить дорассылку", { exact: true }).waitFor();
      assert.match(await page.locator("dialog[open]").innerText(), /#71[\s\S]*01.03–14.03[\s\S]*Новых получателей: 2/);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      if (process.env.BROWSER_EVIDENCE_DIR) {
        const dir = process.env.BROWSER_EVIDENCE_DIR;
        await mkdir(dir, { recursive: true });
        await page.screenshot({ path: resolve(dir, `additional-payout-320-${theme}.png`) });
      }

      const response = barrier();
      sendOverride(async (route, _fixture, commit) => {
        const oldSnapshot = structuredClone(commit());
        await response.hold();
        return route.fulfill({ json: oldSnapshot });
      });
      await confirm(page).evaluate((button) => { button.click(); button.click(); });
      await response.entered;
      assert.deepEqual(sent, [{ id: 71, ids: [2, 5] }]);
      const current = fixtures.get(71);
      current.recipients.find((row) => row.user_id === 2).status = "failed";
      const refreshed = page.waitForResponse((response) =>
        response.request().method() === "GET" && new URL(response.url()).pathname === "/api/admin/payouts/71",
      );
      await emit(71);
      await refreshed;
      await page.waitForFunction(() => document.querySelector('[data-user-row="2"] .user-membership')?.getClientRects().length);
      response.release();
      await page.getByText("Добавлено 2 получателя. Рассылка запущена", { exact: true }).waitFor();
      await tab("recipients");
      assert.match(await page.locator('[data-recipient-row="102"]').innerText(), /Ошибка/);
      await page.locator('[data-expand-recipient="103"]').click();
      await page.getByRole("button", { name: "Отметить выплаченным" }).click();
      await confirm(page).click();
      await page.getByText(/Оплата получателя в выплате #71 отмечена/).waitFor();
      assert.deepEqual(paid, [{ expected_snapshot_version: 3 }]);
      assert.match(await page.locator('[data-recipient-row="101"]').innerText(), /Выплачено/);

      current.payout = payout(71, "partially_failed");
      await emit(71);
      await tab("users");
      await checkbox(page, 6).check();
      assert.equal(await checkbox(page, 2).isDisabled(), true);
      await sendButton(page).click();
      await confirm(page).click();
      await page.getByText("Добавлен 1 получатель. Рассылка запущена", { exact: true }).waitFor();
      assert.deepEqual(sent.at(-1), { id: 71, ids: [6] });
      current.payout = payout(71, "completed");
      await emit(71);
      await page.waitForFunction(() => [...document.querySelectorAll("input[data-user-id]")].every((item) => item.disabled));
      assert.equal(await sendButton(page).isHidden(), true);
    });
  });
}

test("additional payout rechecks changed confirmations and reconciles ambiguous responses", async () => {
  await withApp("light", async ({ page, choose, emit, fixtures, sent, sendOverride, detailOverride }) => {
    await choose(71);
    await checkbox(page, 2).check();
    await sendButton(page).click();
    const current = fixtures.get(71);
    current.recipients.push(recipient(2, "payment_required"));
    await emit(71);
    await page.waitForFunction(() => document.querySelector('[data-user-row="2"] .user-membership')?.getClientRects().length);
    await confirm(page).click();
    assert.deepEqual(sent, []);
    await page.getByText(/Подтвердите отправку заново/).waitFor();
    await choose(72);
    await checkbox(page, 1).check();
    await sendButton(page).click();
    await page.evaluate(async () => (await import("/miniapp/js/api.js")).selectPayout(71));
    await confirm(page).click();
    assert.deepEqual(sent, []);
    await choose(72);
    assert.equal(await checkbox(page, 1).isChecked(), true);
    await checkbox(page, 2).check();
    await sendButton(page).click();
    fixtures.get(72).payout = payout(72, "sending");
    await emit(72);
    await page.waitForFunction(() => document.querySelector("#users-lock-note")?.textContent.includes("недоступен для изменения"));
    await confirm(page).click();
    assert.deepEqual(sent, []);
    fixtures.get(72).payout = payout(72, "sent");
    await emit(72);
    await sendButton(page).click();
    sendOverride(async (route, fixture) => {
      fixture.recipients.push(recipient(1, "pending"));
      await route.abort("connectionreset");
    });
    await confirm(page).click();
    await page.getByText(/Не удалось запустить рассылку для выплаты #72/).waitFor();
    assert.equal(await checkbox(page, 1).isDisabled(), true);
    assert.equal(await checkbox(page, 2).isChecked(), true);
    await sendButton(page).click();
    sendOverride(async (route, _fixture, commit) => {
      commit();
      await route.abort("connectionreset");
    });
    await confirm(page).click();
    await page.getByText("Все выбранные уже входят в выплату", { exact: true }).waitFor();
    assert.deepEqual(sent, [{ id: 72, ids: [1, 2] }, { id: 72, ids: [2] }]);

    detailOverride((route) => route.fulfill({ status: 503, json: {} }));
    await emit(72);
    await page.getByText(/Состав выплаты недоступен/).waitFor();
    assert.equal(await sendButton(page).isHidden(), true);
  });
});

test("failed draft selection restores the latest saved selection and waits for membership", async () => {
  await withApp("light", async ({ page, tab, choose, emit, fixtures, sent, detailOverride }) => {
    await page.locator("#period-start").fill("01.03");
    await page.locator("#period-end").fill("14.03");
    await page.locator('[data-action="create-payout"]').click();
    const goSelection = page.getByRole("button", { name: "Перейти к выбору пользователей" });
    await goSelection.waitFor();
    await choose(71);
    await page.locator('[data-action="load-more-users"]').click();
    await checkbox(page, 5).check();
    await checkbox(page, 2).check();
    await tab("composer");

    const draftRequest = barrier();
    detailOverride(async (route) => {
      assert.equal(new URL(route.request().url()).pathname, "/api/admin/payouts/73");
      await draftRequest.hold();
      return route.fulfill({ json: {}, status: 503 });
    });
    await goSelection.click();
    await draftRequest.entered;
    const current = fixtures.get(71);
    current.recipients.push(recipient(2, "payment_required"));
    await emit(71);
    await page.waitForFunction(async () => {
      const { state } = await import("/miniapp/js/store.js");
      const saved = state.selectedUsersByPayout.get(71);
      return state.selectedPayoutId === 73 && saved?.size === 1 && saved.has(5);
    });

    const restoredRequest = barrier();
    detailOverride(async (route) => {
      assert.equal(new URL(route.request().url()).pathname, "/api/admin/payouts/71");
      await restoredRequest.hold();
      return route.fulfill({ json: current });
    });
    const restoreStarted = page.waitForRequest((request) =>
      request.method() === "GET" && new URL(request.url()).pathname === "/api/admin/payouts/71",
    );
    draftRequest.release();
    await restoreStarted;
    await restoredRequest.entered;
    try {
      await page.getByText(/Не удалось загрузить выплату #73/).waitFor();
      await tab("users");
      await page.getByText("Загрузка состава выплаты…").waitFor();
      assert.equal(await checkbox(page, 2).isChecked(), false);
      assert.equal(await checkbox(page, 2).isDisabled(), true);
      assert.equal(await checkbox(page, 5).isChecked(), true);
      assert.equal(await checkbox(page, 5).isDisabled(), true);
      assert.equal(await sendButton(page).isDisabled(), true);
      assert.equal(await sendButton(page).isHidden(), true);
    } finally {
      restoredRequest.release();
    }
    await page.locator('[data-user-row="2"] .user-membership').waitFor();
    assert.equal(await checkbox(page, 2).isChecked(), false);
    assert.equal(await checkbox(page, 2).isDisabled(), true);
    assert.equal(await checkbox(page, 5).isChecked(), true);
    assert.equal(await checkbox(page, 5).isEnabled(), true);
    assert.equal(await sendButton(page).innerText(), "Дорассылать 1 получателю");
    assert.deepEqual(sent, []);
  });
});

for (const status of [401, 403]) {
  test(`additional payout clears access and pending UI after HTTP ${status}`, async () => {
    await withApp("light", async ({ page, choose, sendOverride }) => {
      await choose(71);
      await checkbox(page, 2).check();
      await sendButton(page).click();
      sendOverride((route) => route.fulfill({ status, json: {} }));
      await confirm(page).click();
      await page.getByRole("alert").filter({ hasText: /Требуется вход|Недостаточно прав/ }).waitFor();
      assert.equal(await page.locator('input[data-user-id]').count(), 0);
      assert.equal(await page.locator('.payout-row').count(), 0);
      assert.equal(await page.evaluate(() => window.testEvents.readyState), 2);
    });
  });
}
