import assert from "node:assert/strict";
import { mkdir, readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { extname, resolve, sep } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium, webkit } from "playwright";

const root = fileURLToPath(new URL("../../frontend", import.meta.url));
const mime = { ".html": "text/html", ".css": "text/css", ".js": "text/javascript" };
const payout = (id, status) => ({
  id, status, workflow_state: status, period_label: "01.03–14.03",
});
const user = (id) => ({ id, full_name: `Участник ${id}`, telegram_id: 80000 + id });
const longGroup = { id: 8, code: "Учебная группа с очень длинным названием для проверки ширины поля" };
const selectionUsers = Array.from({ length: 122 }, (_, index) => ({
  ...user(index + 1),
  study_group: longGroup,
}));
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

async function withApp(theme, scenario, { layout = false, initial = false, platform } = {}) {
  const frontendRoot = initial && process.env.BROWSER_INITIAL_BASELINE_ROOT
    ? resolve(process.env.BROWSER_INITIAL_BASELINE_ROOT)
    : root;
  const fixtures = new Map([
    [71, {
      payout: payout(71, "partially_failed"),
      recipients: [recipient(1, "paid"), recipient(3, "payment_received"), recipient(4, "failed")],
    }],
    [72, { payout: payout(72, "sent"), recipients: [] }],
  ]);
  if (layout) {
    Object.assign(fixtures.get(71).payout, {
      workflow_state: "delivery_errors",
      paid_recipient_count: 1,
      recipient_count: 3,
    });
    fixtures.set(73, { payout: payout(73, "draft"), recipients: [] });
  }
  if (initial) fixtures.set(74, { payout: payout(74, "draft"), recipients: [recipient(1, "pending")] });
  const server = createServer(async (req, res) => {
    const url = new URL(req.url, "http://localhost");
    const file = resolve(frontendRoot, url.pathname.replace(/^\/miniapp\/?/, "") || "index.html");
    if (!file.startsWith(frontendRoot + sep)) return res.writeHead(403).end();
    try {
      const body = await readFile(file);
      res.writeHead(200, { "Content-Type": mime[extname(file)] || "application/octet-stream" }).end(body);
    } catch {
      res.writeHead(404).end();
    }
  });
  const engine = platform === "ios" || (layout && process.env.BROWSER_SELECTION_ENGINE === "webkit")
    ? webkit : chromium;
  const browser = await engine.launch();
  try {
    await new Promise((done) => server.listen(0, "127.0.0.1", done));
    const page = await browser.newPage({
      viewport: { width: 320, height: 740 },
      isMobile: layout,
      hasTouch: layout,
    });
    page.setDefaultTimeout(5000);
    const errors = [];
    const unexpected = [];
    const sent = [];
    const initialReceipts = new Map();
    const paid = [];
    let nextSend;
    let nextDetail;
    let nextInitialSend;
    let nextInitialPreview;
    page.on("pageerror", (error) => errors.push(error.message));
    await page.addInitScript(({ colorScheme, layout, platform }) => {
      window.Telegram = {
        WebApp: {
          initData: "test-admin", colorScheme, platform, themeParams: {},
          safeAreaInset: { bottom: layout ? 24 : 0 },
          ready() {}, expand() {}, onEvent() {},
        },
      };
      window.EventSource = class extends EventTarget {
        static CLOSED = 2;
        readyState = 1;
        constructor() { super(); window.testEvents = this; }
        close() { this.readyState = 2; }
      };
    }, { colorScheme: theme, layout, platform });
    await page.route("https://telegram.org/**", (route) => route.abort());
    await page.route("**/api/**", async (route) => {
      const { pathname, searchParams } = new URL(route.request().url());
      const method = route.request().method();
      const json = (body, status = 200) => route.fulfill({ json: body, status });
      const base = [
        ["/api/admin/admin-directory", []], ["/api/admin/admin-invitations", []],
        ["/api/admin/study-groups", layout ? [longGroup] : []],
        ["/api/admin/me", { telegram_user_id: 123, role: "owner", is_admin: true }],
        ["/api/admin/events-token", { expires_in: 300 }],
        ["/api/admin/conversations/summary", { unread_count: 0 }],
      ];
      for (const [path, body] of base) if (pathname === path) return json(body);
      if (pathname === "/api/admin/users") {
        const offset = Number(searchParams.get("offset") || 0);
        const search = searchParams.get("search");
        if (layout) {
          const limit = Number(searchParams.get("limit") || 50);
          const groupId = searchParams.get("study_group_id");
          const filtered = selectionUsers.filter((entry) =>
            (!search || entry.full_name.includes(search)) &&
            (!groupId || String(entry.study_group.id) === groupId),
          );
          return json({
            items: filtered.slice(offset, offset + limit),
            offset,
            has_more: offset + limit < filtered.length,
          });
        }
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
      if (initial && fixture && method === "POST" && ["/send-preview", "/send-selected-v2", "/send-selected"].includes(match[2])) {
        const { user_ids: ids, confirmed_user_ids: confirmed } = route.request().postDataJSON();
        const buildPreview = () => {
          const saved = new Set(fixture.recipients.map((row) => row.user_id));
          const recipients = [...new Set([...saved, ...ids])].sort((a, b) => a - b).map((uid) => ({
            user_id: uid,
            full_name: uid === 1 ? `Участник 1 ${"длинная фамилия ".repeat(4).trim()}` : user(uid).full_name,
            registered: true,
            saved: saved.has(uid),
          }));
          return { recipient_count: recipients.length, recipients };
        };
        if (match[2] === "/send-preview") {
          const preview = buildPreview();
          const override = nextInitialPreview;
          nextInitialPreview = undefined;
          if (override) await override();
          return json(preview);
        }
        sent.push({ id, ids, confirmed });
        const key = route.request().headers()["idempotency-key"];
        const receiptKey = `${id}:${key}`;
        if (initialReceipts.has(receiptKey)) return json(initialReceipts.get(receiptKey));
        let dropResponse = false;
        if (nextInitialSend) {
          const override = nextInitialSend;
          nextInitialSend = undefined;
          dropResponse = (await override(fixture)) === "drop-response";
        }
        const preview = buildPreview();
        const resolved = preview.recipients.map((row) => row.user_id);
        if (JSON.stringify(confirmed) !== JSON.stringify(resolved)) {
          return json({ detail: { code: "payout_recipient_set_changed", preview } }, 409);
        }
        fixture.recipients = resolved.map((uid) => recipient(uid, "pending"));
        fixture.payout = payout(id, "sending");
        if (match[2] === "/send-selected") return json(fixture);
        assert.ok(key);
        const receipt = { payout_id: id, status: "queued", recipient_count: resolved.length };
        initialReceipts.set(receiptKey, receipt);
        return dropResponse ? route.abort("connectionreset") : json(receipt);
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
      initialSendOverride: (override) => { nextInitialSend = override; },
      initialPreviewOverride: (override) => { nextInitialPreview = override; },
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

async function selectionGeometry(page, width) {
  const layout = await page.evaluate(() => {
    const bounds = (selector) => document.querySelector(selector).getBoundingClientRect().toJSON();
    const field = (selector) => {
      const style = getComputedStyle(document.querySelector(selector));
      return ["borderTop", "borderRadius", "backgroundColor", "paddingInlineStart", "fontSize", "lineHeight"]
        .map((key) => style[key]);
    };
    const text = (selector) => {
      const element = document.querySelector(selector);
      const range = document.createRange();
      range.selectNodeContents(element);
      return Array.from(range.getClientRects(), (rect) => rect.toJSON());
    };
    return {
      documentWidth: document.documentElement.scrollWidth,
      search: bounds(".search-field"),
      group: bounds("#users-group-filter"),
      searchStyle: field(".search-field"),
      groupStyle: field("#users-group-filter"),
      nav: bounds(".bottom-nav"),
      bar: bounds("#selection-bar"),
      count: bounds("#selected-count"),
      clear: bounds('[data-action="clear-selection"]'),
      send: bounds('[data-action="send-payout"]'),
      countText: text("#selected-count"),
      clearText: text('[data-action="clear-selection"]'),
      sendText: text('[data-action="send-payout"]'),
    };
  });
  assert.ok(layout.documentWidth <= width, `horizontal overflow at ${width}px`);
  assert.equal(layout.search.height, 46, `search field at ${width}px`);
  assert.equal(layout.group.height, 46, `group filter at ${width}px`);
  assert.equal(layout.search.left, layout.group.left);
  assert.equal(layout.search.right, layout.group.right);
  assert.deepEqual(layout.searchStyle, layout.groupStyle);
  if (width < 760) assert.ok(layout.bar.bottom <= layout.nav.top);
  for (const [box, lines] of [
    [layout.count, layout.countText],
    [layout.clear, layout.clearText],
    [layout.send, layout.sendText],
  ]) {
    assert.ok(box.left >= layout.bar.left && box.right <= layout.bar.right);
    assert.ok(box.top >= layout.bar.top && box.bottom <= layout.bar.bottom);
    assert.equal(lines.length, 1, `wrapped selection text at ${width}px`);
    const [line] = lines;
    assert.ok(line.left >= box.left && line.right <= box.right, `clipped selection text at ${width}px`);
    assert.ok(line.top >= box.top && line.bottom <= box.bottom, `clipped selection text at ${width}px`);
  }
  assert.ok(layout.clear.height >= 44 && layout.send.height >= 44);
  for (const [left, right] of [
    [layout.count, layout.clear], [layout.count, layout.send], [layout.clear, layout.send],
  ]) {
    assert.ok(left.right <= right.left || left.bottom <= right.top, `overlapping actions at ${width}px`);
  }
  return layout;
}

test("iOS group filter accepts another tap after dismissing the native picker", async () => {
  await withApp("light", async ({ page, choose }) => {
    const group = page.getByRole("combobox", { name: "Учебная группа" });
    const usersRequests = [];
    const requestsUsers = (request) => new URL(request.url()).pathname === "/api/admin/users";
    page.on("request", (request) => {
      if (requestsUsers(request)) usersRequests.push(new URL(request.url()).searchParams.get("study_group_id"));
    });
    await choose(73);
    await checkbox(page, 1).check();
    const requestsBefore = usersRequests.length;
    await group.evaluate((select) => {
      window.groupEvents = [];
      for (const type of ["pointerdown", "blur", "click"]) {
        select.addEventListener(type, (event) => {
          window.groupEvents.push([type, event.isTrusted, event.defaultPrevented]);
        });
      }
    });
    const readEvents = () => page.evaluate(() => window.groupEvents.splice(0));
    const tap = async () => {
      await group.tap();
      return readEvents();
    };
    const activation = [["pointerdown", true, false], ["click", true, false]];
    assert.deepEqual(await tap(), activation, "ordinary first activation");

    // Headless WebKit cannot dismiss the iPhone system picker. Model the DOM focus it leaves.
    await group.focus();
    await group.dispatchEvent("pointerdown", { pointerType: "mouse", bubbles: true });
    assert.deepEqual(await readEvents(), [["pointerdown", false, false]], "mouse preserves focus");
    const evidence = process.env.BROWSER_EVIDENCE_DIR;
    if (evidence) {
      await mkdir(evidence, { recursive: true });
      await page.screenshot({ path: resolve(evidence, "iphone-group-picker.png") });
    }
    const reactivation = [["blur", true, false], ...activation];
    assert.deepEqual(await tap(), reactivation, "dismissal without change");
    assert.equal(await group.inputValue(), "");
    assert.equal(usersRequests.length, requestsBefore);

    await Promise.all([
      page.waitForResponse((response) =>
        requestsUsers(response.request()) && new URL(response.url()).searchParams.get("study_group_id") === "8"),
      group.selectOption("8"),
    ]);
    await group.focus();
    await readEvents();
    assert.deepEqual(await tap(), reactivation, "dismissal after choosing a group");
    assert.equal(await group.inputValue(), "8");
    assert.deepEqual(usersRequests.slice(requestsBefore), ["8"]);
    assert.ok(await checkbox(page, 1).isChecked());
  }, { layout: true, platform: "ios" });
});

for (const theme of ["light", "dark"]) {
  test(`selection layout comparison in ${theme}`, async () => {
    await withApp(theme, async ({ page, choose }) => {
      const search = page.getByRole("textbox", { name: "Поиск по ФИО" });
      const group = page.getByRole("combobox", { name: "Учебная группа" });
      const bar = page.locator("#selection-bar");
      const count = page.locator("#selected-count");
      const clear = bar.getByRole("button", { name: "Снять выбор" });
      const cancel = page.locator("#confirm-dialog").getByRole("button", { name: "Отмена" });
      const initialLayouts = new Map();
      for (const [mode, id, label] of [["initial", 73, "Разослать"], ["additional", 71, "Дорассылать"]]) {
        await page.setViewportSize({ width: 320, height: 740 });
        await choose(id);
        assert.equal(await bar.isHidden(), true);
        assert.equal(await count.textContent(), "0 получателей");
        await search.fill("Участник 122");
        await page.waitForFunction(() => document.querySelectorAll("[data-user-row]").length === 1);
        await checkbox(page, 122).check();
        assert.equal(await count.textContent(), "1 получатель");
        assert.equal(await bar.getByRole("button", {
          name: label, description: "1 получатель", exact: true,
        }).count(), 1);
        await page.evaluate(() => {
          document.activeElement.blur();
          window.scrollTo(0, 0);
        });
        const dir = process.env.BROWSER_EVIDENCE_DIR;
        if (dir) {
          await mkdir(dir, { recursive: true });
          await page.screenshot({ path: resolve(dir, `selection-${mode}-320-${theme}.png`) });
        }

        await group.selectOption(String(longGroup.id));
        assert.equal(await group.locator("option:checked").textContent(), longGroup.code);
        if (dir && mode === "additional") {
          await page.screenshot({ path: resolve(dir, `selection-long-group-320-${theme}.png`) });
        }
        for (const width of [320, 390, 768, 1280]) {
          await page.setViewportSize({ width, height: 740 });
          const layout = await selectionGeometry(page, width);
          const geometry = [layout.bar, layout.count, layout.clear, layout.send];
          if (mode === "initial") initialLayouts.set(`1-${width}`, geometry);
          else assert.deepEqual(geometry, initialLayouts.get(`1-${width}`), `mode shift at ${width}px`);
          if (width >= 390) {
            assert.ok(layout.count.bottom > layout.clear.top, `one line expected at ${width}px`);
          }
        }
        await page.setViewportSize({ width: 320, height: 740 });
        await clear.click();
        assert.equal(await bar.isHidden(), true);
        assert.equal(await count.textContent(), "0 получателей");
        assert.equal(await checkbox(page, 122).isChecked(), false);
        await group.selectOption("");
        await search.fill("");
        await checkbox(page, 6).waitFor();
        while (await page.getByRole("button", { name: "Загрузить ещё" }).isVisible()) {
          const more = page.waitForResponse((response) =>
            new URL(response.url()).pathname === "/api/admin/users" &&
            Number(new URL(response.url()).searchParams.get("offset")) > 0,
          );
          await page.getByRole("button", { name: "Загрузить ещё" }).click();
          await more;
          await page.waitForFunction(() => !document.querySelector("#users-more-state").textContent.includes("Загружаем"));
        }
        await checkbox(page, 122).waitFor();

        let selected = 0;
        for (const [amount, nominative, dative] of [
          [1, "получатель", "получателю"], [2, "получателя", "получателям"],
          [5, "получателей", "получателям"], [21, "получатель", "получателю"],
          [119, "получателей", "получателям"],
        ]) {
          await page.locator("input[data-user-id]:enabled").evaluateAll((inputs, { start, end }) => {
            inputs.slice(start, end).forEach((input) => input.click());
          }, { start: selected, end: amount });
          selected = amount;
          assert.equal(await count.textContent(), `${amount} ${nominative}`);
          assert.equal(await sendButton(page).textContent(), label);
          if (mode === "additional") {
            await sendButton(page).click();
            assert.equal(await page.locator("#dialog-content").innerText(), `Выплата: #71\nПериод: 01.03–14.03\nНовых получателей: ${amount}`);
            assert.equal(await confirm(page).innerText(), `Дорассылать ${amount} ${dative}`);
            await cancel.click();
          }
        }
        for (const width of [320, 390, 768, 1280]) {
          await page.setViewportSize({ width, height: 740 });
          const layout = await selectionGeometry(page, width);
          const geometry = [layout.bar, layout.count, layout.clear, layout.send];
          if (mode === "initial") initialLayouts.set(`119-${width}`, geometry);
          else assert.deepEqual(geometry, initialLayouts.get(`119-${width}`), `mode shift at ${width}px`);
          if (dir && width === 390) {
            await page.evaluate(() => scrollTo(0, 0));
            await page.screenshot({ path: resolve(dir, `selection-${mode}-119-390-${theme}.png`) });
            if (mode === "additional") {
              await sendButton(page).click();
              await page.screenshot({ path: resolve(dir, `selection-confirm-119-390-${theme}.png`) });
              await cancel.click();
            }
          }
        }
        await page.setViewportSize({ width: 320, height: 740 });
        const enlarged = await page.addStyleTag({ content: "#selection-bar strong, #selection-bar button { font-size: 22px; }" });
        const stacked = await selectionGeometry(page, 320);
        assert.ok(stacked.send.top >= stacked.clear.bottom);
        assert.equal(stacked.send.left, stacked.clear.left);
        assert.equal(stacked.bar.right - stacked.send.right, stacked.send.left - stacked.bar.left);
        await enlarged.evaluate((style) => style.remove());

        await page.evaluate(() => scrollTo(0, 0));
        await page.waitForFunction(() => scrollY <= 1);
        await search.evaluate((input) => input.focus({ preventScroll: true }));
        await page.evaluate(() => {
          // A focused search with a smaller visual viewport simulates the on-screen keyboard.
          Object.defineProperty(visualViewport, "height", { configurable: true, value: innerHeight - 300 });
          visualViewport.dispatchEvent(new Event("resize"));
          Object.defineProperty(visualViewport, "offsetTop", { configurable: true, value: 12 });
          visualViewport.dispatchEvent(new Event("scroll"));
        });
        await page.waitForFunction(() => {
          const bar = document.querySelector("#selection-bar");
          const screen = document.querySelector('[data-screen="users"]');
          return Number.parseFloat(getComputedStyle(screen).paddingBottom) === bar.offsetHeight + 288;
        });
        await page.evaluate(() => scrollTo(0, document.documentElement.scrollHeight));
        await page.waitForFunction(() => {
          const scrolling = document.scrollingElement;
          return scrolling.scrollHeight - scrolling.clientHeight - scrolling.scrollTop <= 1;
        });
        const keyboard = await page.evaluate(() => ({
          navBottom: document.querySelector(".bottom-nav").getBoundingClientRect().bottom,
          navHeight: document.querySelector(".bottom-nav").getBoundingClientRect().height,
          barTop: document.querySelector("#selection-bar").getBoundingClientRect().top,
          finalRowTop: document.querySelector('[data-user-row="122"]').getBoundingClientRect().top,
          finalRowBottom: document.querySelector('[data-user-row="122"]').getBoundingClientRect().bottom,
          visualTop: visualViewport.offsetTop,
          visualBottom: visualViewport.height + visualViewport.offsetTop,
        }));
        assert.equal(keyboard.navBottom, keyboard.visualBottom);
        assert.equal(keyboard.navHeight, 88);
        assert.ok(
          keyboard.finalRowTop >= keyboard.visualTop && keyboard.finalRowBottom <= keyboard.barTop,
          JSON.stringify(keyboard),
        );
        await search.blur();
        await page.evaluate(() => {
          delete visualViewport.height;
          delete visualViewport.offsetTop;
          visualViewport.dispatchEvent(new Event("resize"));
          scrollTo(0, 0);
        });
        await clear.click();
        assert.equal(await bar.isHidden(), true);
      }
    }, { layout: true });
  });
}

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
      assert.equal(await sendButton(page).innerText(), "Дорассылать");
      if (process.env.BROWSER_EVIDENCE_DIR) {
        const dir = process.env.BROWSER_EVIDENCE_DIR;
        await mkdir(dir, { recursive: true });
        await page.screenshot({ path: resolve(dir, `additional-payout-bar-320-${theme}.png`) });
      }
      await sendButton(page).click();
      await page.getByText("Подтвердить дорассылку", { exact: true }).waitFor();
      assert.match(await page.locator("dialog[open]").innerText(), /#71[\s\S]*01.03–14.03[\s\S]*Новых получателей: 2/);
      assert.equal(await confirm(page).innerText(), "Дорассылать 2 получателям");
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
      snapshotPhone(current.recipients.find((row) => row.id === 103), "+79000000101", 3);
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

test("Additional payout rejection is visible while the selection list is scrolled", async () => {
  await withApp("dark", async ({ page, choose, sendOverride, sent }) => {
    await choose(71);
    await checkbox(page, 40).check();
    const send = sendButton(page);
    sendOverride((route) => route.fulfill({ status: 400, json: { detail: "Тестовый отказ" } }));
    await send.press("Enter");
    await confirm(page).press("Enter");
    const toast = page.locator("#toast");
    await toast.getByText(/Не удалось запустить рассылку для выплаты #71.*Проверьте данные выплаты/).waitFor();
    assert.doesNotMatch(await toast.innerText(), /Тестовый отказ/);
    await page.waitForFunction(() => document.activeElement?.dataset.action === "send-payout");
    const geometry = await toast.evaluate((element) => {
      const notice = element.getBoundingClientRect();
      const action = document.activeElement.getBoundingClientRect();
      return { scroll: scrollY, top: notice.top, bottom: notice.bottom, buttonTop: action.top, height: innerHeight };
    });
    assert.ok(geometry.scroll > 750);
    assert.ok(geometry.top >= 0 && geometry.bottom <= geometry.height);
    assert.ok(geometry.bottom <= geometry.buttonTop);
    assert.ok(await checkbox(page, 40).isChecked());
    assert.deepEqual(sent, [{ id: 71, ids: [40] }]);
    if (process.env.BROWSER_EVIDENCE_DIR) {
      const dir = process.env.BROWSER_EVIDENCE_DIR;
      await mkdir(dir, { recursive: true });
      await page.screenshot({ path: resolve(dir, "additional-payout-rejection-scrolled.png") });
    }
    await choose(72);
    assert.ok(await toast.isHidden());
  }, { layout: true });
});

test("An additional payout rejection only appears on its loaded selection screen", async () => {
  await withApp("dark", async ({ page, tab, choose, sendOverride, detailOverride, sent }) => {
    await choose(71);
    await checkbox(page, 40).check();
    const response = barrier();
    sendOverride(async (route) => {
      await response.hold();
      return route.fulfill({ status: 400, json: { detail: "Тестовый запоздалый отказ" } });
    });
    await sendButton(page).press("Enter");
    await confirm(page).press("Enter");
    await response.entered;
    try {
      await page.keyboard.press("Escape");
      await page.locator("#confirm-dialog").waitFor({ state: "hidden" });
      await tab("composer");
    } finally {
      response.release();
    }
    await page.waitForFunction(async () => !(await import("/miniapp/js/store.js")).state.loading.sendPayout);
    const toast = page.locator("#toast");
    assert.ok(await toast.isHidden());
    assert.deepEqual(sent, [{ id: 71, ids: [40] }]);
    await choose(72);
    assert.ok(await toast.isHidden());

    const detail = barrier();
    detailOverride(async (route, fixture) => {
      await detail.hold();
      return route.fulfill({ json: fixture });
    });
    await tab("payouts");
    await page.locator('[data-payout-id="71"]').click();
    await detail.entered;
    try {
      await tab("users");
      assert.ok(await page.locator("#selection-payout-context").isHidden());
      assert.ok(await toast.isHidden());
    } finally {
      detail.release();
    }
    await toast.getByText(/Не удалось запустить рассылку для выплаты #71.*Проверьте данные выплаты/).waitFor();
    assert.doesNotMatch(await toast.innerText(), /Тестовый запоздалый отказ/);
    assert.ok(await checkbox(page, 40).isChecked());
    await tab("composer");
    assert.ok(await toast.isHidden());
    await tab("users");
    assert.ok(await toast.isHidden());
  }, { layout: true });
});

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
    await page.getByText(/Рассылка для выплаты #72. Результат действия неизвестен/).waitFor();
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
    const goSelection = page.getByRole("button", { name: "Выбрать получателей" });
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
    await page.evaluate(async () => {
      window.testPayoutState = (await import("/miniapp/js/store.js")).state;
    });
    await emit(71);
    // Keep the predicate synchronous so polling checks the condition, rather than the promise.
    await page.waitForFunction(() => {
      const state = window.testPayoutState;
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
      const pending = await page.evaluate(() => {
        const state = window.testPayoutState;
        const list = document.querySelector("#users-list");
        const note = document.querySelector("#users-lock-note");
        const send = document.querySelector('[data-action="send-payout"]');
        const visible = (element) => Boolean(element?.getClientRects().length &&
          getComputedStyle(element).visibility === "visible");
        const readCheckbox = (id) => {
          const input = list.querySelector(`input[data-user-id="${id}"]`);
          return input ? { checked: input.checked, disabled: input.disabled } : null;
        };
        return {
          state: {
            payoutId: state.selectedPayoutId,
            detailId: state.selectedPayoutDetail?.payout?.id ?? null,
            loading: state.loading.recipients,
            view: state.activeMobileView,
            selectedUsers: [...state.selectedUsers].sort((a, b) => a - b),
            savedUsers: [...(state.selectedUsersByPayout.get(71) || [])].sort((a, b) => a - b),
          },
          dom: {
            payoutId: list.dataset.payoutId,
            selectedUsers: list.dataset.selectedUsers,
            loadingNote: note?.textContent,
            loadingNoteVisible: visible(note),
            user2: readCheckbox(2),
            user5: readCheckbox(5),
            send: send ? { disabled: send.disabled, visible: visible(send) } : null,
          },
        };
      });
      assert.deepEqual(pending, {
        state: { payoutId: 71, detailId: null, loading: true, view: "users", selectedUsers: [5], savedUsers: [5] },
        dom: {
          payoutId: "71",
          selectedUsers: "5",
          loadingNote: "Загрузка состава выплаты…",
          loadingNoteVisible: true,
          user2: { checked: false, disabled: true },
          user5: { checked: true, disabled: true },
          send: { disabled: true, visible: false },
        },
      });
    } finally {
      restoredRequest.release();
    }
    await page.locator('[data-user-row="2"] .user-membership').waitFor();
    assert.equal(await checkbox(page, 2).isChecked(), false);
    assert.equal(await checkbox(page, 2).isDisabled(), true);
    assert.equal(await checkbox(page, 5).isChecked(), true);
    assert.equal(await checkbox(page, 5).isEnabled(), true);
    assert.equal(await sendButton(page).innerText(), "Дорассылать");
    assert.deepEqual(sent, []);
  });
});

for (const status of [401, 403]) {
  test(`additional payout clears access and pending UI after HTTP ${status}`, async () => {
    await withApp("light", async ({ page, choose, sendOverride }) => {
      await choose(71);
      await checkbox(page, 2).check();
      await sendButton(page).click();
      await page.evaluate(async () => {
        const { state } = await import("/miniapp/js/store.js");
        state.deferredPayoutNotices.set(72, { message: "Тестовый отказ", kind: "error" });
      });
      sendOverride((route) => route.fulfill({ status, json: {} }));
      await confirm(page).click();
      await page.getByRole("alert").filter({ hasText: /Требуется вход|Недостаточно прав/ }).waitFor();
      assert.equal(await page.locator('input[data-user-id]').count(), 0);
      assert.equal(await page.locator('.payout-row').count(), 0);
      assert.equal(await page.evaluate(async () =>
        (await import("/miniapp/js/store.js")).state.deferredPayoutNotices.size,
      ), 0);
      assert.equal(await page.evaluate(() => window.testEvents.readyState), 2);
    });
  });
}

for (const theme of ["light", "dark"]) {
  test(`initial payout confirmation lists saved and selected users (${theme})`, async () => {
    await withApp(theme, async ({ page, choose, sent, initialSendOverride }) => {
      await choose(74);
      const dialog = page.locator("#confirm-dialog");
      const summary = page.locator("#dialog-content");
      const list = page.getByRole("list", { name: "Получатели рассылки" });
      const baseline = Boolean(process.env.BROWSER_INITIAL_BASELINE_ROOT);
      const evidence = process.env.BROWSER_EVIDENCE_DIR;
      if (evidence) await mkdir(evidence, { recursive: true });
      if (!baseline) {
        const clear = page.getByRole("button", { name: "Снять выбор", exact: true });
        assert.equal(await page.locator("#selected-count").innerText(), "1 получатель");
        assert.equal(await clear.isDisabled(), true);
        assert.equal(await checkbox(page, 1).isChecked(), true);
        assert.equal(await checkbox(page, 1).isDisabled(), true);
        assert.equal(await page.locator('[data-user-row="1"]').getByText("В черновике").isVisible(), true);
        await sendButton(page).click();
        await dialog.waitFor();
        assert.match(await summary.innerText(), /Получателей: 1/);
        assert.equal(await confirm(page).innerText(), "Разослать 1 пользователю");
        assert.match(await list.innerText(), /#1 · в черновике/);
        if (evidence) await page.screenshot({ path: resolve(evidence, `97-saved-only-${theme}-320.png`) });
        await page.keyboard.press("Escape");
        await dialog.waitFor({ state: "hidden" });
      }
      await checkbox(page, 2).check();
      if (!baseline) {
        assert.equal(await page.locator("#selected-count").innerText(), "2 получателя");
        assert.equal(await page.getByRole("button", { name: "Снять выбор", exact: true }).isEnabled(), true);
      }
      await sendButton(page).click();
      await dialog.waitFor();
      assert.match(await summary.innerText(), baseline ? /Получателей: 1/ : /Получателей: 2/);
      if (!baseline) {
        assert.match(await list.innerText(), /Участник 1 .*#1 · в черновике/);
        assert.match(await list.innerText(), /Участник 2 · #2/);
      }
      for (const width of [320, 390, 768, 1280]) {
        await page.setViewportSize({ width, height: 740 });
        assert.ok(await dialog.evaluate((node) =>
          node.scrollWidth <= node.clientWidth &&
          node.getBoundingClientRect().right <= window.innerWidth));
        if (evidence) await page.screenshot({
          path: resolve(evidence, `97-${baseline ? "before" : "after"}-${theme}-${width}.png`),
        });
      }
      if (baseline) return;
      assert.deepEqual(sent, []);
      const keys = [];
      page.on("request", (request) => {
        if (request.url().endsWith("/send-selected-v2")) keys.push(request.headers()["idempotency-key"]);
      });
      initialSendOverride((fixture) => fixture.recipients.push(recipient(3, "pending")));
      await confirm(page).click();
      await page.getByText("Состав изменился. Проверьте обновлённый список.").waitFor();
      assert.match(await summary.innerText(), /Получателей: 3/);
      assert.match(await list.innerText(), /Участник 3 · #3 · в черновике/);
      assert.deepEqual(sent, [{ id: 74, ids: [2], confirmed: [1, 2] }]);
      await confirm(page).click();
      await dialog.waitFor({ state: "hidden" });
      assert.deepEqual(sent, [
        { id: 74, ids: [2], confirmed: [1, 2] },
        { id: 74, ids: [2], confirmed: [1, 2, 3] },
      ]);
      assert.equal(keys.length, 2);
      assert.notEqual(keys[0], keys[1]);
    }, { initial: true, layout: true });
  });
}

test("a new selection can request a preview while its previous preview is waiting", async () => {
  await withApp("light", async ({ page, choose, initialPreviewOverride }) => {
    await choose(74);
    await checkbox(page, 2).check();
    const waiting = barrier();
    initialPreviewOverride(waiting.hold);
    await sendButton(page).click();
    await waiting.entered;
    try {
      assert.equal(await sendButton(page).isDisabled(), true);
      assert.equal(await sendButton(page).getAttribute("aria-busy"), "true");
      assert.equal(await sendButton(page).innerText(), "Сверяем…");
      const evidence = process.env.BROWSER_EVIDENCE_DIR;
      if (evidence) {
        await mkdir(evidence, { recursive: true });
        await page.screenshot({ path: resolve(evidence, "97-preview-loading-light-320.png") });
      }

      await checkbox(page, 3).check();
      assert.equal(await sendButton(page).isEnabled(), true);
      await sendButton(page).click();
      await page.locator("#confirm-dialog").waitFor();
      assert.match(await page.locator("#dialog-content").innerText(), /Получателей: 3/);
      assert.match(await page.locator("#dialog-recipients").innerText(), /Участник 3 · #3/);
      await page.keyboard.press("Escape");
      assert.equal(await sendButton(page).evaluate((element) => document.activeElement === element), true);
    } finally {
      waiting.release();
    }
  }, { initial: true, layout: true });
});

test("SSE refresh during initial send still shows the updated confirmation from 409", async () => {
  await withApp("light", async ({ page, choose, emit, fixtures, initialSendOverride, sent }) => {
    await choose(74);
    await checkbox(page, 2).check();
    await sendButton(page).click();
    const waiting = barrier();
    initialSendOverride(waiting.hold);
    await confirm(page).click();
    await waiting.entered;
    try {
      fixtures.get(74).recipients.push(recipient(3, "pending"));
      await emit(74);
      await page.locator('[data-recipient-row="103"]').waitFor({ state: "attached" });
    } finally {
      waiting.release();
    }
    await page.getByText("Состав изменился. Проверьте обновлённый список.").waitFor();
    assert.match(await page.locator("#dialog-content").innerText(), /Получателей: 3/);
    assert.deepEqual(sent, [{ id: 74, ids: [2], confirmed: [1, 2] }]);
    await confirm(page).click();
    await page.locator("#confirm-dialog").waitFor({ state: "hidden" });
    assert.deepEqual(sent.at(-1), { id: 74, ids: [2], confirmed: [1, 2, 3] });
  }, { initial: true, layout: true });
});

for (const stage of ["preview", "send"]) {
  test(`late initial payout ${stage} cannot reopen the previous payout after navigation`, async () => {
    await withApp("light", async ({
      page, choose, fixtures, initialPreviewOverride, initialSendOverride,
    }) => {
      await choose(74);
      await checkbox(page, 2).check();
      const waiting = barrier();
      if (stage === "preview") initialPreviewOverride(waiting.hold);
      else initialSendOverride(waiting.hold);
      await sendButton(page).click();
      if (stage === "send") await confirm(page).click();
      await waiting.entered;
      const response = page.waitForResponse((response) =>
        response.url().endsWith(`/74/${stage === "preview" ? "send-preview" : "send-selected-v2"}`)
      );
      try {
        if (stage === "send") {
          fixtures.get(74).recipients.push(recipient(3, "pending"));
          await page.keyboard.press("Escape");
        }
        await choose(73);
      } finally {
        waiting.release();
      }
      assert.equal((await response).status(), stage === "preview" ? 200 : 409);
      await checkbox(page, 4).check();
      await sendButton(page).click();
      await page.locator("#confirm-dialog").waitFor();
      assert.match(await page.locator("#dialog-content").innerText(), /Выплата: #73/);
      assert.match(await page.locator("#dialog-recipients").innerText(), /Участник 4 · #4/);
    }, { initial: true, layout: true });
  });
}

const snapshotPhone = (row, phone, version) => {
  row.payment_profile_snapshot = { raw_payment_details: `Телефон: ${phone}` };
  row.payment_snapshot_version = version;
};

test("a payout refresh denied during SSE clears an open payment confirmation", async () => {
  await withApp("light", async ({ page, choose, tab, emit, fixtures, detailOverride, paid }) => {
    const phone = "+79000000101";
    snapshotPhone(fixtures.get(71).recipients[1], phone, 3);
    await choose(71);
    await tab("recipients");
    await page.locator('[data-expand-recipient="103"]').click();
    await page.getByRole("button", { name: "Отметить выплаченным" }).click();
    const dialog = page.locator("#confirm-dialog");
    assert.ok((await dialog.innerText()).includes(phone));
    assert.equal(await confirm(page).evaluate((button) => typeof button.onclick), "function");

    detailOverride((route) => route.fulfill({ status: 403, json: {} }));
    await emit(71);
    await page.getByRole("alert").getByText("Недостаточно прав администратора.").waitFor();
    await dialog.waitFor({ state: "hidden" });
    assert.ok(!(await page.locator("body").textContent()).includes(phone));
    assert.deepEqual(await dialog.evaluate((node) => ({
      payload: ["title", "content", "warning", "recipients"].map((id) =>
        node.querySelector(`#dialog-${id}`).textContent,
      ),
      retainedHandlers: [...node.querySelectorAll("#dialog-confirm, [data-dialog-cancel]")]
        .some((button) => button.onclick !== null),
    })), { payload: ["", "", "", ""], retainedHandlers: false });
    await confirm(page).dispatchEvent("click");
    assert.deepEqual(paid, []);
  });
});

test("phone copying serializes clipboard writes and reports only the current card and version", async () => {
  await withApp("light", async ({ page, choose, tab, emit, fixtures }) => {
    const phoneA = "+79000000101";
    const phoneB = "+79000000102";
    const phoneC = "+79000000103";
    snapshotPhone(fixtures.get(71).recipients[1], phoneA, 3);
    const recipientB = recipient(5, "payment_received");
    snapshotPhone(recipientB, phoneB, 3);
    fixtures.get(72).recipients.push(recipientB);
    await page.evaluate(() => {
      window.clipboardWrites = [];
      window.clipboardValue = "";
      window.holdClipboard = true;
      navigator.clipboard.writeText = async (value) => {
        window.clipboardWrites.push(value);
        if (window.holdClipboard) await new Promise((resolve) => { window.completeCopy = resolve; });
        window.clipboardValue = value;
      };
    });
    const copyA = page.locator('[data-copy-recipient="103"]');
    const copyB = page.locator('[data-copy-recipient="105"]');
    await choose(71);
    await tab("recipients");
    await page.locator('[data-expand-recipient="103"]').click();
    await copyA.click();
    await page.waitForFunction(() => window.clipboardWrites.length === 1);

    await choose(72);
    await tab("recipients");
    await page.locator('[data-expand-recipient="105"]').click();
    await copyB.dispatchEvent("click");
    assert.deepEqual(await page.evaluate(() => window.clipboardWrites), [phoneA]);
    assert.equal(await copyB.isDisabled(), true);
    await page.evaluate(() => window.completeCopy());
    await page.locator('[data-copy-recipient="105"][aria-disabled="false"]').waitFor();
    assert.doesNotMatch(await page.locator("#toast").textContent(), /Номер телефона скопирован/);
    await copyB.click();
    await page.waitForFunction(() => window.clipboardWrites.length === 2);

    snapshotPhone(recipientB, phoneC, 4);
    await emit(72);
    await page.locator('[data-recipient-details="105"] pre').getByText(phoneC, { exact: false }).waitFor();
    await page.evaluate(() => { window.holdClipboard = false; window.completeCopy(); });
    await page.locator("#snapshot-check-105").getByText("Реквизиты изменились после копирования.", { exact: false }).waitFor();
    assert.doesNotMatch(await page.locator("#toast").textContent(), /Номер телефона скопирован/);
    await copyB.click();
    await page.locator("#toast").getByText("Номер телефона скопирован", { exact: true }).waitFor();
    assert.deepEqual(await page.evaluate(() => [window.clipboardWrites, window.clipboardValue]), [
      [phoneA, phoneB, phoneC], phoneC,
    ]);
  });
});

test("a background refresh exposes changed copied details after a failed automatic check", async () => {
  await withApp("light", async ({ page, choose, tab, emit, fixtures, detailOverride }) => {
    const phoneA = "+79000000101";
    const phoneB = "+79000000102";
    const row = fixtures.get(71).recipients[1];
    snapshotPhone(row, phoneA, 3);
    await page.evaluate(() => {
      navigator.clipboard.writeText = async (value) => { window.clipboardValue = value; };
    });
    await choose(71);
    await tab("recipients");
    await page.locator('[data-expand-recipient="103"]').click();
    await page.locator('[data-copy-recipient="103"]').click();
    await page.locator("#toast").getByText("Номер телефона скопирован", { exact: true }).waitFor();
    detailOverride((route) => route.abort("internetdisconnected"));
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    const message = page.locator("#snapshot-check-103");
    await message.getByText("Не удалось обновить реквизиты.", { exact: false }).waitFor();

    snapshotPhone(row, phoneB, 4);
    await emit(71);
    await page.locator('[data-recipient-details="103"] pre').getByText(phoneB, { exact: false }).waitFor();
    await message.getByText("Реквизиты изменились после копирования.", { exact: false }).waitFor();
    assert.equal(await page.evaluate(() => window.clipboardValue), phoneA);
  });
});

for (const status of [401, 403]) {
  test(`SSE token reauthorization ${status} clears payout data and confirmation`, async () => {
    await withApp("light", async ({ page, choose, tab, fixtures, paid }) => {
      const phone = "+79000000101";
      snapshotPhone(fixtures.get(71).recipients[1], phone, 3);
      await page.evaluate(() => {
        navigator.clipboard.writeText = () => window.holdCopy
          ? new Promise((resolve) => { window.completeCopy = resolve; })
          : Promise.resolve();
      });
      await choose(71);
      await tab("recipients");
      await page.locator('[data-expand-recipient="103"]').click();
      const copy = page.locator('[data-copy-recipient="103"]');
      await copy.click();
      await page.locator("#toast").getByText("Номер телефона скопирован", { exact: true }).waitFor();
      await page.evaluate(() => { window.holdCopy = true; });
      await copy.click();
      await page.waitForFunction(() => window.completeCopy);
      await page.getByRole("button", { name: "Отметить выплаченным" }).click();
      const dialog = page.locator("#confirm-dialog");
      assert.ok((await dialog.innerText()).includes(phone));
      assert.equal(await confirm(page).evaluate((button) => typeof button.onclick), "function");

      await page.route("**/api/admin/events-token", (route) =>
        route.fulfill({ status, json: {} }));
      const denied = page.waitForResponse((response) =>
        response.url().endsWith("/api/admin/events-token") && response.status() === status);
      await page.evaluate(() => window.testEvents.onerror());
      await (await denied).finished();
      await dialog.waitFor({ state: "hidden" });
      assert.ok(!(await page.locator("body").textContent()).includes(phone));
      assert.deepEqual(await dialog.evaluate((node) => ({
        payload: ["title", "content", "warning", "recipients"].map((id) =>
          node.querySelector(`#dialog-${id}`).textContent,
        ),
        retainedHandlers: [...node.querySelectorAll("#dialog-confirm, [data-dialog-cancel]")]
          .some((button) => button.onclick !== null),
      })), { payload: ["", "", "", ""], retainedHandlers: false });
      await page.evaluate(() => window.completeCopy());
      await page.waitForFunction(async () => {
        const { state } = await import("/miniapp/js/store.js");
        return !state.loading.copyRecipientPhone;
      });
      assert.equal(await page.evaluate(async () => {
        const { state } = await import("/miniapp/js/store.js");
        return state.lastCopiedRecipientSnapshot;
      }), null);
      await confirm(page).dispatchEvent("click");
      assert.deepEqual(paid, []);
    });
  });
}

test("snapshot check compares the last copy after clearing selection and switching payouts", async () => {
  await withApp("light", async ({ page, choose, tab, fixtures }) => {
    const phoneA = "+79000000101";
    const phoneB = "+79000000102";
    const phoneOther = "+79000000105";
    const row = fixtures.get(71).recipients[1];
    const otherRow = recipient(5, "payment_received");
    snapshotPhone(row, phoneA, 3);
    snapshotPhone(otherRow, phoneOther, 3);
    fixtures.get(72).recipients.push(otherRow);
    await page.evaluate(() => {
      window.holdCopy = true;
      navigator.clipboard.writeText = async (value) => {
        if (window.holdCopy) await new Promise((resolve) => { window.completeCopy = resolve; });
        window.clipboardValue = value;
      };
    });
    const expand = async (payoutId, id) => {
      await choose(payoutId);
      await tab("recipients");
      const button = page.locator(`[data-expand-recipient="${id}"]`);
      if (await button.getAttribute("aria-expanded") !== "true") await button.click();
    };
    const message = page.locator("#snapshot-check-103");
    await expand(71, 103);
    await page.locator('[data-copy-recipient="103"]').click();
    await page.waitForFunction(() => window.completeCopy);
    snapshotPhone(row, phoneB, 4);
    await tab("payouts");
    await page.getByRole("button", { name: "Снять выбор" }).click();

    await expand(72, 105);
    await page.evaluate(() => { window.holdCopy = false; window.completeCopy(); });
    await page.locator('[data-copy-recipient="105"][aria-disabled="false"]').waitFor();
    await expand(71, 103);
    await message.getByText("Реквизиты изменились после копирования.", { exact: false }).waitFor();
    assert.equal(await page.evaluate(() => window.clipboardValue), phoneA);
    assert.doesNotMatch(await message.innerText(), /Версия совпала/);

    await expand(72, 105);
    await page.locator('[data-copy-recipient="105"]').click();
    await page.waitForFunction((number) => window.clipboardValue === number, phoneOther);
    await expand(71, 103);
    await page.locator('[data-copy-recipient="103"]').waitFor();
    assert.equal(await message.count(), 0);
  });
});

test("SSE reconnect retries a temporary token failure without clearing the payout", async () => {
  await withApp("light", async ({ page, choose, tab, fixtures }) => {
    const phone = "+79000000101";
    snapshotPhone(fixtures.get(71).recipients[1], phone, 3);
    await choose(71);
    await tab("recipients");
    await page.locator('[data-expand-recipient="103"]').click();
    await page.getByRole("button", { name: "Отметить выплаченным" }).click();
    await page.route("**/api/admin/events-token",
      (route) => route.fulfill({ status: 503, json: {} }), { times: 1 });
    const recovered = page.waitForResponse((response) =>
      response.url().endsWith("/api/admin/events-token") && response.ok());
    await page.evaluate(() => {
      window.previousEvents = window.testEvents;
      window.testEvents.onerror();
    });
    await recovered;
    await page.waitForFunction(() => window.testEvents !== window.previousEvents);
    const dialog = page.locator("#confirm-dialog");
    assert.equal(await dialog.isVisible(), true);
    assert.ok((await dialog.innerText()).includes(phone));
  });
});

for (const theme of ["light", "dark"]) {
  test(`initial payout replays after a dropped HTTP response and a worker refresh (${theme})`, async () => {
    await withApp(theme, async ({ page, choose, sent, initialSendOverride, fixtures, emit, detailOverride }) => {
      await choose(74);
      await checkbox(page, 2).check();
      const writes = [];
      page.on("request", (request) => {
        if (request.method() === "POST" && /\/74\/send-(?:selected(?:-v2)?|additional)$/.test(request.url())) {
          writes.push({
            action: new URL(request.url()).pathname.split("/").at(-1),
            key: request.headers()["idempotency-key"],
            body: request.postData(),
          });
        }
      });
      await sendButton(page).click();
      const reconciled = barrier();
      detailOverride(async (route, snapshot) => {
        await reconciled.hold();
        return route.fulfill({ json: snapshot });
      });
      initialSendOverride(() => "drop-response");
      await confirm(page).click();
      await reconciled.entered;
      try {
        const action = sendButton(page);
        assert.equal(await action.getAttribute("aria-disabled"), "true");
        assert.equal(await action.textContent(), "Проверяем…");
        await action.focus();
        await page.keyboard.press("Enter");
        assert.equal(writes.length, 1);
      } finally {
        reconciled.release();
      }
      await page.getByText(/Сервер не подтвердил запуск рассылки для выплаты #74/).waitFor();

      const fixture = fixtures.get(74);
      fixture.payout = {
        ...payout(74, "sent"),
        workflow_state: "awaiting_confirmation",
        recipient_count: fixture.recipients.length,
      };
      fixture.recipients.forEach((row) => { row.status = "sent"; });
      await emit(74);
      await page.waitForFunction(async () =>
        (await import("/miniapp/js/store.js")).state.selectedPayoutDetail?.payout?.status === "sent");
      await choose(73);
      const note = page.locator("#send-retry-note");
      await note.waitFor({ state: "hidden" });
      await choose(74);
      await page.locator("#toast").waitFor({ state: "hidden" });
      const retry = sendButton(page);
      await retry.waitFor();
      assert.equal(await retry.textContent(), "Повторить запрос");
      assert.equal(await page.locator('[data-action="clear-selection"]').isHidden(), true);
      assert.equal(await retry.getAttribute("aria-describedby"), "selected-count send-retry-note");
      assert.match(await note.innerText(), /Результат первой рассылки неизвестен.*тем же подтверждённым составом/);
      const evidence = process.env.BROWSER_EVIDENCE_DIR;
      if (evidence) await mkdir(evidence, { recursive: true });

      await retry.focus();
      for (const width of [320, 390, 768, 1280]) {
        await page.setViewportSize({ width, height: 740 });
        assert.ok(await page.locator("#selection-bar").evaluate((element) => {
          const rect = element.getBoundingClientRect();
          return rect.width > 0 && rect.left >= 0 && rect.right <= innerWidth &&
            element.scrollWidth <= element.clientWidth;
        }));
        if (evidence) await page.screenshot({ path: resolve(evidence, `100-retry-${theme}-${width}.png`) });
      }

      const failed = barrier();
      const dropResponse = async (route) => {
        await failed.hold();
        await route.abort("connectionreset");
      };
      await page.route("**/74/send-selected-v2", dropResponse, { times: 1 });
      await retry.press("Enter");
      await failed.entered;
      try {
        assert.equal(await retry.getAttribute("aria-disabled"), "true");
        assert.equal(await retry.getAttribute("aria-busy"), "true");
        assert.equal(await retry.evaluate((node) => document.activeElement === node), true);
        await page.keyboard.press("Enter");
        assert.equal(writes.length, 2);
      } finally {
        failed.release();
      }
      await page.getByRole("button", { name: "Повторить запрос", exact: true }).waitFor();
      assert.equal(await retry.evaluate((node) => document.activeElement === node), true);

      // An older API does not handle this route. Keep the pending request for the next retry.
      const unavailable = barrier();
      const oldApi = async (route) => {
        await unavailable.hold();
        await route.fulfill({ status: 404, json: { detail: "Not Found" } });
      };
      await page.route("**/74/send-selected-v2", oldApi, { times: 1 });
      await retry.press("Enter");
      await unavailable.entered;
      assert.equal(await retry.evaluate((node) => document.activeElement === node), true);
      unavailable.release();
      await page.getByRole("button", { name: "Повторить запрос", exact: true }).waitFor();
      assert.match(await note.innerText(), /тем же составом.*Проверьте историю выплат или обновите приложение/);
      assert.match(await page.locator("#toast").innerText(), /Проверьте историю выплат или обновите приложение/);
      assert.equal(await retry.evaluate((node) => document.activeElement === node), true);
      await page.setViewportSize({ width: 320, height: 740 });
      if (evidence) await page.screenshot({ path: resolve(evidence, `100-retry-404-${theme}-320.png`) });

      const moved = barrier();
      await page.route("**/74/send-selected-v2", async (route) => {
        await moved.hold();
        await route.abort("connectionreset");
      }, { times: 1 });
      await retry.press("Enter");
      await moved.entered;
      const search = page.getByLabel("Поиск по ФИО", { exact: true });
      try {
        await search.focus();
      } finally {
        moved.release();
      }
      await page.getByRole("button", { name: "Повторить запрос", exact: true }).waitFor();
      assert.equal(await search.evaluate((node) => document.activeElement === node), true);

      const switched = barrier();
      await page.route("**/74/send-selected-v2", async (route) => {
        await switched.hold();
        await route.abort("connectionreset");
      }, { times: 1 });
      await retry.press("Enter");
      await switched.entered;
      try {
        await choose(73);
        await search.focus();
      } finally {
        switched.release();
      }
      await page.waitForFunction(async () => !(await import("/miniapp/js/store.js")).state.loading.sendPayout);
      assert.equal(await note.isHidden(), true);
      assert.equal(await search.evaluate((node) => document.activeElement === node), true);
      await choose(74);
      const refreshed = barrier();
      const context = page.locator("#selection-payout-context");
      detailOverride(async (route, snapshot) => {
        await refreshed.hold();
        return route.fulfill({ json: snapshot });
      });
      await retry.press("Enter");
      await refreshed.entered;
      try {
        await page.getByText("Рассылка для выплаты #74 запущена.").waitFor();
        await retry.waitFor({ state: "hidden" });
        assert.equal(await context.evaluate((node) => document.activeElement === node), true);
        if (evidence) {
          await page.screenshot({ path: resolve(evidence, `100-retry-success-${theme}-320.png`) });
        }
      } finally {
        refreshed.release();
      }
      await checkbox(page, 3).waitFor();
      await page.waitForFunction(async () => !(await import("/miniapp/js/store.js")).state.loading.recipients);
      assert.equal(await context.evaluate((node) => document.activeElement === node), true);
      assert.equal(writes.length, 6);
      assert.equal(writes[0].action, "send-selected-v2");
      assert.ok(writes[0].key);
      assert.ok(writes.every((write) => write.action === writes[0].action &&
        write.key === writes[0].key && write.body === writes[0].body));
      assert.equal(fixture.recipients.length, 2);
      assert.equal(sent.filter((item) => item.confirmed).length, 2);

      await checkbox(page, 3).check();
      await page.getByRole("button", { name: "Дорассылать", exact: true }).click();
      await confirm(page).click();
      await page.waitForFunction(() => document.getElementById("toast")?.textContent.includes("Добавлен 1 получатель"));
      assert.deepEqual(writes.at(-1), {
        action: "send-additional", key: undefined, body: JSON.stringify({ user_ids: [3] }),
      });
      assert.equal(fixture.recipients.length, 3);
    }, { initial: true, layout: true });
  });
}

for (const { status, detail, moveFocus, switchPayout } of [
  { status: 400, detail: "payout can only be sent from draft" },
  { status: 409, detail: "payout_send_key_conflict" },
  { status: 409, detail: "payout_send_key_conflict", moveFocus: true },
  { status: 401, detail: "initData expired" },
  { status: 401, detail: "initData expired", moveFocus: true },
  { status: 403, detail: "admin only" },
  { status: 403, detail: "admin only", moveFocus: true },
  { status: 403, detail: "admin only", switchPayout: true },
]) {
  const scenario = switchPayout ? " after changing payout" : moveFocus ? " with focus moved to search" : "";
  test(`initial payout retry focus after HTTP ${status}${scenario}`, async () => {
    await withApp("light", async ({ page, choose, fixtures, emit, initialSendOverride }) => {
      await choose(74);
      await checkbox(page, 2).check();
      await sendButton(page).press("Enter");
      await confirm(page).waitFor();
      initialSendOverride(() => "drop-response");
      await confirm(page).press("Enter");
      await page.getByRole("button", { name: "Повторить запрос", exact: true }).waitFor();

      const fixture = fixtures.get(74);
      fixture.payout = { ...payout(74, "sent"), workflow_state: "awaiting_confirmation", recipient_count: 2 };
      for (const recipient of fixture.recipients) recipient.status = "sent";
      await emit(74);
      const context = page.locator("#selection-payout-context");
      await context.getByText(/Ожидает подтверждения/).waitFor();

      const finish = barrier();
      await page.route("**/74/send-selected-v2", async (route) => {
        await finish.hold();
        await route.fulfill({ status, json: { detail } });
      }, { times: 1 });
      await sendButton(page).press("Enter");
      await finish.entered;
      const search = page.locator("#users-search");
      const historyTab = page.locator('[data-mobile-view="payouts"]');
      const selectionTab = page.locator('[data-mobile-view="users"]');
      try {
        if (switchPayout) {
          await choose(73);
          await historyTab.focus();
        } else if (moveFocus) {
          await search.fill("Синтетическое Имя");
        } else {
          assert.equal(await sendButton(page).evaluate((node) => document.activeElement === node), true);
        }
      } finally {
        finish.release();
      }
      await sendButton(page).waitFor({ state: "hidden" });
      const accessDenied = status === 401 || status === 403;
      if (accessDenied) {
        const cause = status === 401 ? /Требуется вход через Telegram/ : /Недостаточно прав администратора/;
        await page.locator("#toast").getByText(cause).waitFor();
        await context.waitFor({ state: "hidden" });
        assert.equal(await page.locator("#send-retry-note").isHidden(), true);
        assert.equal(await page.evaluate(async () => {
          const { state } = await import("/miniapp/js/store.js");
          return !state.initData && !state.selectedPayoutId && !state.pendingPayoutSends.size &&
            !state.recipients.length && !state.payouts.length && state.usersSearch === "";
        }), true);
        assert.equal(await search.inputValue(), "");
      } else {
        const cause = detail === "payout_send_key_conflict" ? /другого состава/ : /Не удалось запустить рассылку/;
        await page.locator("#toast").getByText(cause).waitFor();
      }
      const destination = switchPayout ? historyTab : moveFocus ? search : accessDenied ? selectionTab : context;
      assert.equal(await destination.evaluate((node) => document.activeElement === node), true);
      if (moveFocus && !accessDenied) assert.equal(await search.inputValue(), "Синтетическое Имя");
      if (process.env.BROWSER_EVIDENCE_DIR && accessDenied && !scenario) {
        await mkdir(process.env.BROWSER_EVIDENCE_DIR, { recursive: true });
        await page.screenshot({ path: resolve(process.env.BROWSER_EVIDENCE_DIR, `100-retry-auth-${status}-320.png`) });
      }
    }, { initial: true, layout: true });
  });
}


test("a new confirmation from a retry conflict respects focus moved to search", async () => {
  await withApp("light", async ({ page, choose, initialSendOverride }) => {
    await choose(74);
    await checkbox(page, 2).check();
    await sendButton(page).click();
    initialSendOverride(() => "drop-response");
    await confirm(page).click();
    const retry = page.getByRole("button", { name: "Повторить запрос", exact: true });
    await retry.waitFor();

    const finish = barrier();
    const recipients = [1, 2, 3].map((id) => ({
      user_id: id, full_name: user(id).full_name, registered: true, saved: id !== 2,
    }));
    await page.route("**/74/send-selected-v2", async (route) => {
      await finish.hold();
      await route.fulfill({ status: 409, json: {
        detail: { code: "payout_recipient_set_changed", preview: { recipients, recipient_count: recipients.length } },
      } });
    }, { times: 1 });
    await retry.press("Enter");
    await finish.entered;
    const search = page.locator("#users-search");
    try {
      await search.focus();
    } finally {
      finish.release();
    }
    await page.getByText("Нужно заново сверить состав рассылки. Подтвердите получателей.").waitFor();
    assert.equal(await page.locator("#confirm-dialog").isHidden(), true);
    assert.equal(await search.evaluate((node) => document.activeElement === node), true);
  }, { initial: true, layout: true });
});

for (const { status, json } of [
  { status: 200, json: { payout_id: 74, status: "queued", recipient_count: 2 } },
  { status: 401, json: { detail: "initData expired" } },
  { status: 403, json: { detail: "admin only" } },
  { status: 409, json: { detail: "payout_send_key_conflict" } },
]) {
  test(`retry HTTP ${status} with focus on another payout's pending retry`, async () => {
    await withApp("light", async ({ page, choose, initialSendOverride }) => {
      for (const id of [73, 74]) {
        await choose(id);
        await checkbox(page, 2).check();
        await sendButton(page).press("Enter");
        await confirm(page).waitFor();
        initialSendOverride(() => "drop-response");
        await confirm(page).press("Enter");
        await page.getByRole("button", { name: "Повторить запрос", exact: true }).waitFor();
      }

      const finish = barrier();
      await page.route("**/74/send-selected-v2", async (route) => {
        await finish.hold();
        await route.fulfill({ status, json });
      }, { times: 1 });
      await sendButton(page).press("Enter");
      await finish.entered;
      const retry = sendButton(page);
      try {
        await choose(73);
        await retry.focus();
        assert.equal(await retry.getAttribute("aria-disabled"), "true");
        assert.equal(await retry.evaluate((node) => document.activeElement === node), true);
      } finally {
        finish.release();
      }

      await page.waitForFunction(async () => !(await import("/miniapp/js/store.js")).state.loading.sendPayout);
      if (status === 401 || status === 403) {
        const cause = status === 401 ? /Требуется вход через Telegram/ : /Недостаточно прав администратора/;
        await page.locator("#toast").getByText(cause).waitFor();
        await retry.waitFor({ state: "hidden" });
        const selectionTab = page.locator('[data-mobile-view="users"]');
        assert.equal(await selectionTab.evaluate((node) => document.activeElement === node), true);
        assert.equal(await page.evaluate(async () =>
          (await import("/miniapp/js/store.js")).state.pendingPayoutSends.size), 0);
      } else {
        assert.equal(await retry.getAttribute("aria-disabled"), null);
        assert.equal(await retry.evaluate((node) => document.activeElement === node), true);
        assert.equal(await page.evaluate(async () => {
          const { state } = await import("/miniapp/js/store.js");
          return state.selectedPayoutId === 73 && state.pendingPayoutSends.has(73) && !state.pendingPayoutSends.has(74);
        }), true);
      }
    }, { initial: true, layout: true });
  });
}

const oversizedNoticeDetail = "Итоговое уведомление превышает 4096 символов. Проблемных получателей — 3.";

for (const [id, endpoint] of [[74, "send-selected-v2"], [71, "send-additional"]]) {
  test(`Payout length validation displays only the exact count for ${endpoint}`, async () => {
    await withApp("light", async ({ page, choose }) => {
      await choose(id);
      await checkbox(page, 2).check();
      const toast = page.locator("#toast");
      const url = `**/api/admin/payouts/${id}/${endpoint}`;
      for (const [detail, expected] of [
        [oversizedNoticeDetail, oversizedNoticeDetail],
        [oversizedNoticeDetail + " synthetic internal details", "Проверьте данные выплаты и выбранных получателей."],
        [oversizedNoticeDetail + "\n", "Проверьте данные выплаты и выбранных получателей."],
        [oversizedNoticeDetail + "\nsynthetic internal details", "Проверьте данные выплаты и выбранных получателей."],
        [oversizedNoticeDetail.replace("— 3.", "— 9007199254740992."), "Проверьте данные выплаты и выбранных получателей."],
      ]) {
        await page.route(url, (route) => route.fulfill({ status: 400, json: { detail } }), { times: 1 });
        await sendButton(page).click();
        await confirm(page).click();
        await page.locator("#confirm-dialog").waitFor({ state: "hidden" });
        await toast.getByText(`Не удалось запустить рассылку для выплаты #${id}. ${expected}`, { exact: true }).waitFor();
      }
    }, { initial: id === 74 });
  });
}

test("The payout length detail is shown only on exact send requests", async () => {
  await withApp("light", async ({ page }) => {
    for (const [path, method, status, recognized] of [
      ["/admin/payouts/74/send-selected", "POST", 400, true],
      ["/admin/payouts/74/send-selected-v2", "POST", 400, true],
      ["/admin/payouts/74/send-preview", "POST", 400],
      ["/admin/payouts/74/send-selected", "GET", 400],
      ["/admin/payouts/74/send-selected-v2", "GET", 400],
      ["/admin/payouts/74/send-selected-v2", "POST", 422],
      ["/admin/payouts/74/send-selected-v2?unexpected=1", "POST", 400],
    ]) {
      await page.route(new RegExp("/api" + path.replace("?", "\\?") + "$"), (route) =>
        route.fulfill({ status, json: { detail: oversizedNoticeDetail } }), { times: 1 });
      const outcome = await page.evaluate(async ({ path, method }) => {
        const { api } = await import("/miniapp/js/api.js");
        try {
          await api(path, { method });
        } catch (error) {
          return { message: error.message, status: error.status };
        }
      }, { path, method });
      assert.deepEqual(outcome, {
        message: recognized ? oversizedNoticeDetail : "Проверьте данные выплаты и выбранных получателей.",
        status,
      });
    }
  });
});
