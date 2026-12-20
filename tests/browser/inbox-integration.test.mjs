import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createHash } from "node:crypto";
import { mkdir, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { extname, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";
import { chromium, webkit } from "playwright";
import { installResponseCheckpoints, waitForResponseCheckpoint } from "./response-checkpoint.mjs";

const root = resolve(fileURLToPath(new URL("../..", import.meta.url)), "frontend");
const screenshots = process.env.BROWSER_EVIDENCE_DIR || resolve(tmpdir(), "topsbottg-browser-evidence");
const mime = { ".html": "text/html", ".css": "text/css", ".js": "text/javascript" };

const incoming = (id, conversation_id = 11) => ({
  id, conversation_id, direction: "incoming", kind: "text",
  text: "Входящее " + id, caption: null, created_at: "2026-11-15T13:00:00Z",
  author_admin_telegram_id: null, telegram_message_id: id + 100,
  reply_to_telegram_message_id: null, delivery_status: null,
  delivery_error_code: null, attachment: null,
});

const draftPayout = (id) => ({
  id, status: "draft", workflow_state: "draft",
  period_start_day: 1, period_start_month: 11,
  period_end_day: 7, period_end_month: 11, recipient_count: 0,
});

async function withBackend(run, { release = null, engine = chromium } = {}) {
  const assets = release ? "/miniapp/releases/" + release + "/" : "/miniapp/";
  const server = createServer(async (req, res) => {
    const path = new URL(req.url, "http://localhost").pathname;
    if (path !== "/miniapp/" && !path.startsWith(assets)) return res.writeHead(404).end();
    const file = resolve(root, path === "/miniapp/" ? "index.html" : path.slice(assets.length));
    if (file !== resolve(root, "index.html") && !file.startsWith(root + sep))
      return res.writeHead(403).end();
    try {
      const source = await readFile(file);
      res.writeHead(200, { "Content-Type": mime[extname(file)] || "application/octet-stream" });
      res.end(release && path === "/miniapp/" ? source.toString("utf8").replaceAll(
        /\/miniapp\/(app\.js|styles\.css)\?v=[^"]+/g, assets + "$1",
      ) : source);
    } catch { res.writeHead(404).end("Not found"); }
  });
  const db = {
    messages: [incoming(201), incoming(202)],
    payouts: [],
    users: [
      { id: 1, full_name: "Анна Петрова", study_group: { id: 9, code: "Г-9" } },
      { id: 2, full_name: "Иван Иванов", study_group: null },
      { id: 3, full_name: "Новый Пользователь", study_group: null },
    ],
    conversations: [{ id: 11, user_id: 1 }, { id: 12, user_id: 2 }],
    seen: new Map([[123, new Map()], [555, new Map()]]),
    granted: new Set([123, 555]),
    sendByKey: new Map(),
    uploadByKey: new Map(),
    media: new Map(),
    mediaFaults: new Map(),
    revokeOnMediaGet: new Map(),
    failUpload: false,
    legacyHistory: false,
    omitHistoryIds: new Set(),
    requests: [],
    failSend: false,
    failList: false,
    nextMessageId: 300,
    nextConversationId: 13,
    lastKey: null,
    delayedQuery: null,
    delayedOpen: null,
    delayedHistoryPage: null,
    groups: [{ id: 9, code: "Г-9" }, { id: 10, code: "Г-10" }],
    campaigns: [],
    campaignKeys: new Map(),
    nextCampaignId: 1,
    previewFailure: false,
    createFailureAfterCommit: false,
    createWait: null,
    releaseCreate: null,
    retryWaitCampaignId: null,
    releaseRetry: null,
    detailFailureIds: new Set(),
    campaignHistoryFailure: false,
  };

  const json = (route, payload, status = 200, headers) => route.fulfill({
    status, headers, contentType: "application/json", body: JSON.stringify(payload),
  });
  const messagesFor = (id) => db.messages.filter((message) => message.conversation_id === id);
  const unreadFor = (admin, id) =>
    messagesFor(id).filter((message) => message.direction === "incoming" &&
      message.id > (db.seen.get(admin)?.get(id) || 0)).length;
  const userOut = (id) => {
    const user = db.users.find((item) => item.id === id);
    return { id, telegram_id: id + 90000, full_name: user.full_name,
      study_group_id: user.study_group?.id ?? null,
      study_group_name: user.study_group?.code ?? null };
  };
  const conversationOut = (conv, admin) => {
    const latest = messagesFor(conv.id).at(-1) || null;
    return {
      id: conv.id, user: userOut(conv.user_id), last_message: latest,
      last_message_at: latest?.created_at || null, unread_count: unreadFor(admin, conv.id),
    };
  };

  const resolveRecipients = ({ scope, user_ids = [], study_group_ids = [] }) =>
    db.users.filter((user) => user.registered !== false &&
      (scope === "all_registered" || user_ids.includes(user.id) ||
        (user.study_group && study_group_ids.includes(user.study_group.id))))
      .map((user) => ({
        user_id: user.id, full_name: user.full_name,
        study_group_name: user.study_group?.code || null,
      }));
  const recipientDigest = (recipients) => createHash("sha256").update(JSON.stringify(
    [...new Set(recipients.map((row) => row.user_id))].sort((a, b) => a - b),
  )).digest("hex");
  const retryDigest = (item) => createHash("sha256").update(JSON.stringify(
    item.recipients.filter((row) => row.status === "failed").sort((a, b) => a.user_id - b.user_id)
      .map((row) => [row.user_id, Boolean(row.delivery_outcome_uncertain), row.retry_count]),
  )).digest("hex");
  const campaignSummary = (item) => {
    const counts = { queued: 0, sending: 0, sent: 0, failed: 0 };
    for (const recipient of item.recipients) counts[recipient.status]++;
    return {
      id: item.id, text: item.text, recipient_count: item.recipients.length,
      status: counts.sent === item.recipients.length ? "sent" :
        counts.failed === item.recipients.length ? "failed" :
          counts.queued === item.recipients.length ? "queued" :
            counts.queued || counts.sending ? "sending" : "partially_failed",
      created_at: item.created_at, admin_telegram_id: item.actor,
      queued_count: counts.queued, sending_count: counts.sending,
      sent_count: counts.sent, failed_count: counts.failed,
      delivery_outcome_uncertain_count: item.recipients.filter(
        (recipient) => recipient.delivery_outcome_uncertain,
      ).length,
    };
  };

  async function createPage(admin = 123, width = 390) {
    const page = await browser.newPage({ viewport: { width, height: 844 } });
    page.setDefaultTimeout(12000);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await installResponseCheckpoints(page);
    await page.addInitScript((id) => {
      const callbacks = {};
      const backHandlers = new Set();
      window.Telegram = { WebApp: {
        initData: "admin:" + id, colorScheme: "light", themeParams: {}, viewportHeight: innerHeight,
        ready() {}, expand() {},
        onEvent(name, fn) { (callbacks[name] ??= []).push(fn); },
        __callbacks: callbacks,
        BackButton: {
          onClick(handler) { backHandlers.add(handler); },
          offClick(handler) { backHandlers.delete(handler); },
          get listenerCount() { return backHandlers.size; },
          show() {}, hide() {},
          click() { for (const handler of backHandlers) handler(); },
        },
      } };
      window.__sse = [];
      class MockEventSource {
        static CLOSED = 2;
        static OPEN = 1;
        constructor() {
          this.readyState = 1;
          this.listeners = new Map();
          window.__sse.push(this);
          queueMicrotask(() => this.emit("open", {}));
        }
        addEventListener(event, handler) {
          const list = this.listeners.get(event) || [];
          list.push(handler);
          this.listeners.set(event, list);
        }
        emit(event, payload) {
          for (const handler of this.listeners.get(event) || []) {
            handler({ data: JSON.stringify(payload) });
          }
        }
        close() { this.readyState = 2; }
      }
      window.EventSource = MockEventSource;
    }, admin);
    await page.route("https://telegram.org/**", (route) => route.abort());
    await page.route("**/api/**", async (route) => {
      const req = route.request();
      const url = new URL(req.url());
      const path = url.pathname;
      const method = req.method();
      const identity = req.headers()["x-telegram-init-data"] || "";
      const actor = Number(identity.replace("admin:", ""));
      db.requests.push({ method, path, query: url.search, actor,
        contentType: req.headers()["content-type"] || "",
        key: req.headers()["idempotency-key"] || null,
        body: method === "POST" && path.startsWith("/api/admin/message-campaigns") ? req.postData() : null });
      if (path === "/api/admin/events") return json(route, { detail: "SSE mocked separately" }, 501);
      if (!db.granted.has(actor) && path !== "/api/admin/me") return json(route, { detail: "admin only" }, 403);
      if (path === "/api/admin/me") {
        return db.granted.has(actor)
          ? json(route, { telegram_user_id: actor, role: actor === 123 ? "owner" : "admin" })
          : json(route, { detail: "admin only" }, 403);
      }
      if (path === "/api/admin/events-token") return json(route, { expires_in: 60 });
      const mediaMatch = /^\/api\/admin\/chat-messages\/(\d+)\/attachment$/.exec(path);
      if (mediaMatch && method === "GET") {
        const id = Number(mediaMatch[1]);
        if (db.revokeOnMediaGet.get(actor) === id) {
          db.revokeOnMediaGet.delete(actor);
          db.granted.delete(actor);
          return json(route, { detail: "admin only" }, 403);
        }
        const fault = db.mediaFaults.get(id);
        if (fault) return json(route, { detail: fault === 502 ? "attachment unavailable" :
          fault === 415 ? "unsupported attachment type" : "attachment too large" }, fault);
        const blob = db.media.get(id);
        if (!blob) return json(route, { detail: "not found" }, 404);
        return route.fulfill({
          status: 200,
          headers: { "Content-Type": blob.type || "application/octet-stream",
            "Content-Disposition": "attachment; filename*=UTF-8''file",
            "Cache-Control": "private, no-store" },
          body: blob.content,
        });
      }
      if (path === "/api/admin/users") {
        const search = (url.searchParams.get("search") || "").toLowerCase();
        const group = url.searchParams.get("study_group_id");
        const offset = Number(url.searchParams.get("offset") || 0);
        const limit = Number(url.searchParams.get("limit") || 50);
        const matches = db.users.filter((user) =>
          user.full_name.toLowerCase().includes(search) &&
          (!group || String(user.study_group?.id) === group));
        return json(route, {
          items: matches.slice(offset, offset + limit), offset,
          has_more: offset + limit < matches.length,
        });
      }
      if (path === "/api/admin/study-groups") return json(route, db.groups);
      if (path === "/api/admin/payouts") {
        const before = Number(url.searchParams.get("before_id") || Infinity);
        const limit = Number(url.searchParams.get("limit") || 100);
        return json(route, db.payouts.filter((item) => item.id < before).slice(0, limit));
      }
      const payoutMatch = /^\/api\/admin\/payouts\/(\d+)$/.exec(path);
      if (payoutMatch) {
        const id = Number(payoutMatch[1]);
        const payout = db.payouts.find((item) => item.id === id);
        if (!payout) return json(route, { detail: "payout not found" }, 404);
        if (method === "GET") return json(route, { payout, recipients: [] });
        if (method === "DELETE") {
          db.payouts = db.payouts.filter((item) => item.id !== id);
          return route.fulfill({ status: 204 });
        }
      }
      if (path === "/api/admin/admin-directory" ||
          path === "/api/admin/admin-invitations") return json(route, []);
      if (path === "/api/admin/message-campaigns/preview" && method === "POST") {
        if (db.previewFailure) return json(route, { detail: "preview unavailable" }, 503);
        const body = JSON.parse(req.postData() || "{}");
        const recipients = resolveRecipients(body);
        return json(route, { recipient_count: recipients.length, recipients,
          recipient_set_sha256: recipientDigest(recipients) });
      }
      if (path === "/api/admin/message-campaigns" && method === "POST") {
        const body = JSON.parse(req.postData() || "{}");
        const key = actor + ":" + req.headers()["idempotency-key"];
        const existing = db.campaignKeys.get(key);
        if (existing) {
          if (JSON.stringify(existing.payload) !== JSON.stringify(body))
            return json(route, { detail: "idempotency key reused with different payload" }, 409);
          return json(route, campaignSummary(existing.item), 202);
        }
        if (!body.text?.trim()) return json(route, { detail: "blank text" }, 422);
        const recipients = resolveRecipients(body);
        if (body.recipient_set_sha256 !== recipientDigest(recipients))
          return json(route, { detail: "campaign_recipient_set_changed" }, 409);
        if (!recipients.length) return json(route, { detail: "no registered recipients" }, 422);
        const item = {
          id: db.nextCampaignId++, text: body.text, actor,
          created_at: "2026-11-16T12:30:00Z",
          recipients: recipients.map((recipient) =>
            ({ ...recipient, status: "queued", error_code: null, retry_count: 0,
              conversation_id: 10 + recipient.user_id, message_id: 1000 + recipient.user_id })),
        };
        db.campaigns.unshift(item);
        db.campaignKeys.set(key, { payload: body, item });
        if (db.createWait) await new Promise((done) => {
          db.releaseCreate = done;
          db.createWaitReached?.();
        });
        if (db.createFailureAfterCommit) {
          db.createFailureAfterCommit = false;
          return route.abort("failed");
        }
        return json(route, campaignSummary(item), 202);
      }
      if (path === "/api/admin/message-campaigns" && method === "GET") {
        if (db.campaignHistoryFailure)
          return json(route, { detail: "campaign history temporarily unavailable" }, 503);
        const cursor = url.searchParams.get("cursor");
        const offset = cursor ? Number(cursor.slice("offset:".length)) : 0;
        const limit = Number(url.searchParams.get("limit") || 50);
        return json(route, {
          items: db.campaigns.slice(offset, offset + limit).map(campaignSummary),
          next_cursor: offset + limit < db.campaigns.length ?
            "offset:" + (offset + limit) : null,
        });
      }
      const campaignMatch = /^\/api\/admin\/message-campaigns\/(\d+)(\/retry-failed)?$/.exec(path);
      if (campaignMatch) {
        const item = db.campaigns.find((value) => value.id === Number(campaignMatch[1]));
        if (!item) return json(route, { detail: "not found" }, 404);
        if (method === "GET" && !campaignMatch[2]) {
          if (db.detailFailureIds.has(item.id))
            return json(route, { detail: "detail temporarily unavailable" }, 503);
          return json(route, { ...campaignSummary(item), recipients: item.recipients,
            retry_failed_sha256: retryDigest(item) });
        }
        if (method === "POST" && campaignMatch[2]) {
          if (db.retryWaitCampaignId === item.id)
            await new Promise((done) => { db.releaseRetry = done; });
          if (JSON.parse(req.postData() || "{}").retry_failed_sha256 !== retryDigest(item))
            return json(route, { detail: "campaign_retry_set_changed" }, 409);
          for (const recipient of item.recipients) {
            if (recipient.status !== "failed") continue;
            recipient.status = "queued";
            recipient.error_code = null;
            recipient.retry_count++;
          }
          return json(route, campaignSummary(item));
        }
      }
      if (path === "/api/admin/conversations/summary") {
        return json(route, { unread_count: db.conversations.reduce((sum, conv) =>
          sum + unreadFor(actor, conv.id), 0) });
      }
      if (path === "/api/admin/conversations" && method === "GET") {
        if (db.failList) return json(route, { detail: "Список временно недоступен" }, 503);
        const query = url.searchParams.get("query") || "";
        if (query === db.delayedQuery?.query) await db.delayedQuery.response;
        const group = url.searchParams.get("study_group_id");
        const cursor = url.searchParams.get("cursor");
        const limit = Math.min(50, Number(url.searchParams.get("limit") || 50));
        const items = db.conversations.filter((conv) => {
          const user = userOut(conv.user_id);
          return user.full_name.toLowerCase().includes(query.toLowerCase()) &&
            (!group || String(user.study_group_id) === group);
        });
        const offset = cursor ? Number(cursor.replace("offset:", "")) : 0;
        return json(route, { items: items.slice(offset, offset + limit).map((conv) =>
          conversationOut(conv, actor)),
        next_cursor: offset + limit < items.length ? "offset:" + (offset + limit) : null });
      }
      if (path === "/api/admin/conversations" && method === "POST") {
        const { user_id } = JSON.parse(req.postData() || "{}");
        const held = db.delayedOpen?.userId === user_id ? db.delayedOpen : null;
        if (held) await held.response;
        if (!db.users.find((u) => u.id === user_id)) return json(route, { detail: "not found" }, 404);
        let conv = db.conversations.find((c) => c.user_id === user_id);
        if (!conv) { conv = { id: db.nextConversationId++, user_id }; db.conversations.push(conv); }
        return json(route, { conversation_id: conv.id }, 200, held ? { "x-test-checkpoint": "late-open" } : undefined);
      }
      const match = /^\/api\/admin\/conversations\/(\d+)\/(messages|read|attachments)$/.exec(path);
      if (match) {
        const cid = Number(match[1]), action = match[2];
        if (!db.conversations.some((conv) => conv.id === cid)) return json(route, { detail: "not found" }, 404);
        if (action === "messages" && method === "GET") {
          const before = url.searchParams.get("before");
          if (before === db.delayedHistoryPage?.before) await db.delayedHistoryPage.response;
          const limit = Number(url.searchParams.get("limit") || 50);
          const all = messagesFor(cid).filter((message) => !db.omitHistoryIds.has(message.id) &&
            (before === null || message.id < Number(before))).sort((a, b) => a.id - b.id);
          const page = all.slice(-limit);
          const through = db.seen.get(actor).get(cid) ?? null;
          const firstUnread = messagesFor(cid).filter((message) =>
            message.direction === "incoming" && message.id > (through ?? 0))
            .sort((a, b) => a.id - b.id)[0]?.id ?? null;
          return json(route, { items: page.map((row) => ({
            ...row, own_request_key: db.legacyHistory ? undefined :
              row.author_admin_telegram_id === actor ? row.own_request_key : null,
          })),
            next_cursor: all.length > page.length ? String(page[0].id) : null,
            last_read_message_id: through, first_unread_message_id: firstUnread });
        }
        if (action === "attachments" && method === "POST") {
          const rawType = req.headers()["content-type"] || "";
          if (!/^multipart\/form-data;\s*boundary=/.test(rawType))
            return json(route, { detail: "multipart/form-data required" }, 415);
          const raw = req.postDataBuffer().toString("utf8");
          const field = (name) => {
            const found = new RegExp('name="' + name + '"\\r\\n\\r\\n([^\\r]*)\\r\\n').exec(raw);
            return found?.[1] ?? null;
          };
          const kind = field("kind");
          const caption = field("caption") || "";
          const reply = field("reply_to_message_id");
          const filename = /name="file"; filename="([^"]+)"/.exec(raw)?.[1];
          if (!filename || !kind) return json(route, { detail: "file and kind required" }, 422);
          const key = req.headers()["idempotency-key"];
          const existing = db.uploadByKey.get(key);
          if (existing && (existing.caption !== caption || existing.kind !== kind ||
            existing.filename !== filename || existing.reply !== reply))
            return json(route, { detail: "key conflict" }, 409);
          const fault = db.uploadFault || null;
          if (fault) return json(route, { detail: fault === 413 ? "file_too_large" :
            fault === 415 ? "file_signature_mismatch" : "telegram temporarily unavailable" }, fault);
          const message = existing?.message || {
            id: db.nextMessageId++, conversation_id: cid, direction: "outgoing",
            kind, text: null, caption, created_at: "2026-11-15T13:01:00Z",
            author_admin_telegram_id: actor, telegram_message_id: null, own_request_key: key,
            reply_to_message_id: reply == null ? null : Number(reply),
            reply_to_telegram_message_id: null, delivery_status: "queued",
            delivery_error_code: null,
            attachment: { kind, filename, size: req.postDataBuffer().length,
              mime_type: kind === "photo" ? "image/jpeg" : kind === "voice" ?
                "audio/ogg" : "application/pdf", available: false },
          };
          if (!existing) {
            db.uploadByKey.set(key, { kind, caption, reply, filename, message, raw });
            db.messages.push(message);
          }
          if (db.failUpload) { db.failUpload = false; return route.abort("failed"); }
          return json(route, { message }, 202);
        }
        if (action === "messages" && method === "POST") {
          const body = JSON.parse(req.postData());
          const key = req.headers()["idempotency-key"];
          db.lastKey = key;
          const existing = db.sendByKey.get(key);
          if (existing && (existing.text !== body.text ||
            existing.reply_to_message_id !== (body.reply_to_message_id ?? null)))
            return json(route, { detail: "conflict" }, 409);
          const message = existing || {
            id: db.nextMessageId++, conversation_id: cid, direction: "outgoing",
            kind: "text", text: body.text, caption: null,
            created_at: "2026-11-15T13:01:00Z", author_admin_telegram_id: actor,
            own_request_key: key, reply_to_message_id: body.reply_to_message_id ?? null,
            telegram_message_id: null, reply_to_telegram_message_id: null,
            delivery_status: "queued", delivery_error_code: null, attachment: null,
          };
          if (!existing) { db.sendByKey.set(key, message); db.messages.push(message); }
          if (db.failSend) { db.failSend = false; return route.abort("failed"); }
          return json(route, { message }, 202);
        }
        if (action === "read" && method === "POST") {
          const body = JSON.parse(req.postData());
          const previous = db.seen.get(actor).get(cid) || 0;
          const newId = Math.max(previous, body.last_read_message_id);
          db.seen.get(actor).set(cid, newId);
          return json(route, { last_read_message_id: newId, unread_count: unreadFor(actor, cid) });
        }
      }
      return json(route, { detail: "unexpected endpoint" }, 501);
    });
    await page.goto("http://127.0.0.1:" + server.address().port + "/miniapp/");
    await page.locator("#inbox-open").waitFor({ state: db.granted.has(admin) ? "visible" : "hidden" });
    if (db.granted.has(admin)) await page.waitForFunction(() => document.querySelector("#inbox-open:not(.hidden)") != null);
    return { page, errors, admin };
  }

  const browser = await engine.launch({ headless: true });
  try {
    await new Promise((done) => server.listen(0, "127.0.0.1", done));
    await run({ db, createPage, browser, unreadFor });
  } finally {
    await browser.close();
    if (server.listening) await new Promise((done) => server.close(done));
  }
}

async function pagedInbox(page) {
  const rows = [
    { id: 11, user: { full_name: "Анна Петрова" }, last_message: "Синтетическое сообщение" },
    ...Array.from({ length: 53 }, (_, index) => ({
      id: 100 + index, user: { full_name: "Тестовый диалог " + (index + 2) },
      last_message: "Синтетическое сообщение",
    })),
  ];
  const snapshots = new Map();
  const requests = [];
  let intercept = async () => 200;
  await page.route(/\/api\/admin\/conversations\?/, async (route) => {
    const params = new URL(route.request().url()).searchParams;
    const cursor = params.get("cursor");
    const query = params.get("query") || "";
    const [sid, offset] = cursor ? cursor.split(":").map(Number) : [snapshots.size + 1, 0];
    if (!cursor) snapshots.set(sid, structuredClone(rows.filter((item) =>
      item.user.full_name.toLowerCase().includes(query.toLowerCase()))));
    const request = { sid, offset, query };
    requests.push(request);
    const status = await intercept(request);
    if (status !== 200) return route.fulfill({ status, json: {
      detail: status === 422 ? "invalid cursor" : "test failure",
    } });
    const data = snapshots.get(sid);
    const limit = Number(params.get("limit"));
    return route.fulfill({ json: {
      items: data.slice(offset, offset + limit),
      next_cursor: offset + limit < data.length ? sid + ":" + (offset + limit) : null,
    } });
  });
  return { rows, requests, snapshots, intercept(next) { intercept = next; } };
}

async function emitInboxBurst(page, count = 1, type = "chat.changed") {
  await page.evaluate(({ count, type }) => {
    for (let i = 0; i < count; ++i) window.__sse.at(-1).emit(type, { conversation_id: 152 });
  }, { count, type });
}

async function expectConversationRows(page, count) {
  await page.waitForFunction((wanted) =>
    document.querySelectorAll("[data-inbox-conversation]").length === wanted, count);
  const ids = await page.locator("[data-inbox-conversation]").evaluateAll((rows) =>
    rows.map((row) => row.dataset.inboxConversation));
  assert.equal(new Set(ids).size, count);
}

test("Conversation refresh preserves depth and anchor, batching bursts received during a snapshot", async () => {
  await withBackend(async ({ createPage }) => {
    const { page, errors } = await createPage(123, 390);
    const api = await pagedInbox(page);
    const list = page.locator("#inbox-conversations");
    const anchor = list.locator('[data-inbox-conversation="115"]');
    const offset = () => anchor.evaluate((row) =>
      row.getBoundingClientRect().top - row.parentElement.getBoundingClientRect().top);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-more").click();
    await expectConversationRows(page, 54);
    await anchor.evaluate((row) => {
      const list = row.parentElement;
      list.scrollTop += row.getBoundingClientRect().top - list.getBoundingClientRect().top + 8;
      row.focus({ preventScroll: true });
    });
    if (process.env.BROWSER_EVIDENCE_DIR) {
      await mkdir(screenshots, { recursive: true });
      await page.screenshot({ path: resolve(screenshots, "inbox-54-conversations.png") });
    }
    const initialOffset = await offset();
    const before = api.requests.length;
    const nextPage = page.waitForRequest((request) => request.url().includes("cursor=2%3A50"));
    const release = Promise.withResolvers();
    api.intercept(async ({ sid, offset }) => {
      if (sid === 2 && offset === 50) await release.promise;
      return 200;
    });
    try {
      await emitInboxBurst(page, 12);
      await nextPage;
      assert.equal(await list.locator("button").count(), 54);
      const changed = api.rows.pop();
      changed.last_message = "Новое событие из второй страницы";
      api.rows.unshift(changed);
      await emitInboxBurst(page, 12);
    } finally {
      release.resolve();
    }
    await list.getByText("Новое событие из второй страницы").waitFor();
    await expectConversationRows(page, 54);
    assert.deepEqual(api.requests.slice(before).map(({ sid, offset }) => [sid, offset]),
      [[2, 0], [2, 50], [3, 0], [3, 50]]);
    assert.equal([...api.snapshots.values()].slice(1).reduce((sum, rows) => sum + rows.length, 0), 108);
    assert.ok(Math.abs((await offset()) - initialOffset) <= 1);
    assert.equal(await page.evaluate(() => document.activeElement?.dataset.inboxConversation), "115");

    await list.getByText("Анна Петрова").click();
    await page.locator('[data-inbox-message="202"]').waitFor();
    const reconnect = api.requests.length;
    api.rows[0].last_message = "Обновление после переподключения";
    const reloaded = page.waitForResponse((response) =>
      response.url().includes("cursor=4%3A50"));
    await emitInboxBurst(page, 8, "open");
    await reloaded;
    assert.equal(await page.locator("#inbox-conversation-name").textContent(), "Анна Петрова");
    assert.deepEqual(api.requests.slice(reconnect).map(({ sid, offset }) => [sid, offset]), [[4, 0], [4, 50]]);
    await page.locator("#inbox-back").click();
    await list.getByText("Обновление после переподключения").waitFor();
    await expectConversationRows(page, 54);
    assert.deepEqual(errors, []);
  });
});

test("Conversation refresh returns offscreen keyboard focus to the list without activating another row", async () => {
  await withBackend(async ({ createPage }) => {
    const { page } = await createPage(123, 320);
    const api = await pagedInbox(page);
    const list = page.locator("#inbox-conversations");
    const anchor = list.locator('[data-inbox-conversation="115"]');
    const anchorOffset = () => anchor.evaluate((row) =>
      row.getBoundingClientRect().top - row.parentElement.getBoundingClientRect().top);

    await page.locator("#inbox-open").click();
    await page.locator("#inbox-more").click();
    await expectConversationRows(page, 54);
    await anchor.evaluate((row) => {
      const list = row.parentElement;
      list.scrollTop += row.getBoundingClientRect().top - list.getBoundingClientRect().top + 8;
    });
    await list.locator('[data-inbox-conversation="118"]').focus();
    await page.keyboard.press("Tab");
    assert.equal(await page.evaluate(() => document.activeElement?.dataset.inboxConversation), "119");
    const before = await anchorOffset();

    const [moved] = api.rows.splice(api.rows.findIndex((item) => item.id === 119), 1);
    moved.last_message = "Обновление у клавиатурного фокуса";
    api.rows.unshift(moved);
    await emitInboxBurst(page);
    await list.getByText(moved.last_message).waitFor();
    await expectConversationRows(page, 54);
    assert.ok(Math.abs((await anchorOffset()) - before) <= 1);
    assert.equal(await page.evaluate(() => document.activeElement?.id), "inbox-conversations");
    assert.equal(await list.evaluate((node) => getComputedStyle(node).outlineStyle), "solid");
    await page.keyboard.press("Enter");
    assert.equal(await page.locator("#inbox-history-screen").isVisible(), false);
    await mkdir(screenshots, { recursive: true });
    await page.screenshot({ path: resolve(screenshots, "inbox-focus-after-reordering-320.png") });

    await page.keyboard.press("Tab");
    assert.equal(await page.evaluate(() => document.activeElement?.dataset.inboxConversation), "116");
    assert.ok(Math.abs((await anchorOffset()) - before) <= 1);
    await page.keyboard.press("Enter");
    assert.equal(await page.locator("#inbox-conversation-name").textContent(), "Тестовый диалог 18");
  });
});

test("Conversation list recovers an expired cursor and preserves the previous snapshot on page failure", async () => {
  await withBackend(async ({ createPage }) => {
    const { page } = await createPage(123, 390);
    const list = page.locator("#inbox-conversations");
    const api = await pagedInbox(page);
    await page.locator("#inbox-open").click();
    await expectConversationRows(page, 50);
    api.intercept(async ({ sid, offset }) => sid === 1 && offset === 50 ? 422 : 200);
    await page.locator("#inbox-more").click();
    await expectConversationRows(page, 54);
    assert.deepEqual(api.requests.map(({ sid, offset }) => [sid, offset]),
      [[1, 0], [1, 50], [2, 0], [2, 50]]);

    api.rows[0].last_message = "Новый снимок после повтора";
    api.intercept(async ({ sid, offset }) => sid === 3 && offset === 50 ? 503 : 200);
    await emitInboxBurst(page);
    await page.locator("#inbox-list-retry").waitFor();
    await expectConversationRows(page, 54);
    assert.equal(await list.getByText("Новый снимок после повтора").count(), 0);
    await page.locator("#inbox-list-retry").click();
    await list.getByText("Новый снимок после повтора").waitFor();
    await expectConversationRows(page, 54);
    assert.deepEqual(api.requests.slice(4).map(({ sid, offset }) => [sid, offset]),
      [[3, 0], [3, 50], [4, 0], [4, 50]]);

    const nextPage = page.waitForRequest((request) => request.url().includes("cursor=5%3A50"));
    const release = Promise.withResolvers();
    api.intercept(async ({ sid, offset }) => {
      if (sid === 5 && offset === 50) await release.promise;
      return 200;
    });
    try {
      await emitInboxBurst(page);
      await nextPage;
      const cancelled = page.waitForEvent("requestfailed", {
        predicate: (request) => request.url().includes("cursor=5%3A50"),
      });
      await page.locator("#inbox-search").fill("Анна");
      await emitInboxBurst(page, 8);
      await expectConversationRows(page, 1);
      await cancelled;
    } finally {
      release.resolve();
    }
    assert.equal(await list.getByText("Анна Петрова").count(), 1);
    assert.deepEqual(api.requests.slice(-3),
      [{ sid: 5, offset: 0, query: "" }, { sid: 5, offset: 50, query: "" }, { sid: 6, offset: 0, query: "Анна" }]);
  });
});

test("HTTP inbox, SSE delivery, independent admin read markers, reload and navigation", async () => {
  await withBackend(async ({ db, createPage, unreadFor }) => {
    db.payouts.push(draftPayout(71));
    const owner = await createPage(123, 390);
    const admin = await createPage(555, 1280);
    const a = owner.page, b = admin.page;
    assert.equal(await a.locator("#inbox-unread").innerText(), "2");
    assert.equal(await b.locator("#inbox-unread").innerText(), "2");
    assert.deepEqual((await a.locator("[data-mobile-view]").allTextContents()).map((s) => s.trim()),
      ["Создать", "Выбор", "Получатели", "История"]);
    await a.evaluate(async () => {
      const { state } = await import("/miniapp/js/store.js");
      state.selectedPayoutId = 71;
      state.selectedUsers = new Set([1, 2]);
      state.selectedUsersByPayout.set(71, new Set([1, 2]));
    });
    await a.locator("#inbox-open").click();
    await a.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await a.locator("#inbox-history [data-inbox-message='202']").waitFor();
    await a.waitForFunction(() => document.querySelector("#inbox-unread").textContent === "0");
    assert.equal(unreadFor(123, 11), 0);
    assert.equal(unreadFor(555, 11), 2);
    assert.equal(await b.locator("#inbox-unread").innerText(), "2");

    await a.locator("#inbox-text").fill("Ответ через outbox");
    await a.locator("#inbox-send").click();
    await a.locator("#inbox-history").getByText("Ответ через outbox").waitFor();
    await a.locator("#inbox-history").getByText("В очереди").waitFor();
    assert.ok(db.lastKey && db.lastKey.length > 10);
    assert.equal(db.sendByKey.size, 1);
    assert.equal(db.requests.filter((entry) =>
      entry.path.endsWith("/messages") && entry.method === "POST").length, 1);

    db.sendByKey.get(db.lastKey).delivery_status = "sent";
    db.sendByKey.get(db.lastKey).telegram_message_id = 701;
    db.messages.push(incoming(203));
    await Promise.all([a,b].map((page) => page.evaluate(() =>
      window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }))));
    await a.locator("#inbox-history").getByText("Отправлено").waitFor();
    await b.waitForFunction(() => document.querySelector("#inbox-unread").textContent === "3");
    await a.locator("#inbox-history [data-inbox-message='203']").waitFor();
    assert.equal(await b.locator("#inbox-unread").innerText(), "3");

    const selectedRefresh = a.waitForResponse((response) =>
      new URL(response.url()).pathname === "/api/admin/payouts/71" && response.ok(),
    );
    await a.evaluate(() => window.__sse.at(-1).onerror());
    await selectedRefresh;
    await a.locator("#inbox-history [data-inbox-message='203']").waitFor();
    assert.deepEqual(await a.evaluate(async () => {
      const { state } = await import("/miniapp/js/store.js");
      return [state.selectedPayoutId, [...state.selectedUsers], [...state.selectedUsersByPayout.get(71)]];
    }), [71, [1, 2], [1, 2]]);
    await a.locator("#inbox-close").click();
    for (const view of ["composer", "users", "recipients", "payouts"]) {
      await a.locator('[data-mobile-view="' + view + '"]').click();
      assert.equal(await a.locator('[data-screen="' + view + '"]').isVisible(), true);
    }

    await a.reload();
    await a.locator("#inbox-open").waitFor({ state: "visible" });
    await a.locator("#inbox-open").click();
    await a.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await a.locator("#inbox-history [data-inbox-message='300']").waitFor();
    assert.equal(db.sendByKey.size, 1);
    await mkdir(screenshots, { recursive: true });
    await a.screenshot({ path: resolve(screenshots, "inbox-api-mobile.png") });
    await b.locator("#inbox-open").click();
    await b.screenshot({ path: resolve(screenshots, "inbox-api-desktop.png") });
    assert.deepEqual(owner.errors, []);
    assert.deepEqual(admin.errors, []);
  });
});

test("HTTP inbox: stale search, cursor, retry after lost 202, authorization revocation", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.legacyHistory = true;
    const { page, errors } = await createPage(555);
    await page.locator("#inbox-open").click();
    const held = Promise.withResolvers();
    db.delayedQuery = { query: "Анна", response: held.promise };
    const started = page.waitForRequest((request) =>
      new URL(request.url()).searchParams.get("query") === "Анна");
    await page.locator("#inbox-search").fill("Анна");
    await started;
    const staleCancelled = page.waitForEvent("requestfailed", {
      predicate: (request) => new URL(request.url()).searchParams.get("query") === "Анна",
    });
    try {
      await page.locator("#inbox-search").fill("Иван");
      await page.locator("#inbox-conversations").getByText("Иван Иванов").waitFor();
      await staleCancelled;
    } finally {
      held.resolve();
    }
    assert.equal(await page.locator("#inbox-conversations").getByText("Анна Петрова").count(), 0);

    await page.locator("#inbox-search").fill("");
    await page.locator("#inbox-conversations").getByText("Анна Петрова").waitFor();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator("#inbox-history [data-inbox-message='202']").waitFor();
    db.failSend = true;
    await page.locator("#inbox-text").fill("Повтор с тем же ключом");
    await page.locator("#inbox-send").click();
    await page.locator("#inbox-history").getByText("Повтор с тем же ключом").waitFor();
    await page.locator("#inbox-history").getByText("Результат неизвестен").waitFor();
    const reconcile = page.getByRole("button", { name: "Сверить и повторить" });
    await page.route("**/api/admin/conversations/11/messages?*", (route) =>
      route.fulfill({ status: 503, json: {} }), { times: 1 });
    await reconcile.press("Enter");
    await page.locator("#inbox-compose-status").getByText(/Не удалось сверить историю/).waitFor();
    await reconcile.waitFor();
    assert.equal(await reconcile.evaluate((node) => node === document.activeElement), true);
    if (process.env.BROWSER_EVIDENCE_DIR) {
      await mkdir(screenshots, { recursive: true });
      await page.screenshot({ path: resolve(screenshots, "failed-chat-check-keyboard.png") });
    }
    assert.equal(db.requests.filter((req) => req.method === "POST" &&
      req.path === "/api/admin/conversations/11/messages").length, 1);
    const check = page.waitForRequest((req) => req.method() === "GET" &&
      new URL(req.url()).pathname === "/api/admin/conversations/11/messages");
    await reconcile.press("Enter");
    await check;
    const confirmed = page.locator("#inbox-history .inbox-message").filter({ hasText: "Повтор с тем же ключом" })
      .filter({ hasText: "В очереди" });
    await confirmed.waitFor();
    assert.equal(await confirmed.evaluate((node) => node === document.activeElement), true);
    const attempts = db.requests.filter((req) =>
      req.method === "POST" && req.path === "/api/admin/conversations/11/messages");
    assert.equal(attempts.length, 2);
    assert.equal(attempts[0].key, attempts[1].key);
    assert.equal(db.sendByKey.size, 1);
    assert.equal(await page.locator("#inbox-history .inbox-message")
      .filter({ hasText: "Повтор с тем же ключом" }).count(), 1);

    db.granted.delete(555);
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await page.locator("#inbox-open").waitFor({ state: "hidden" });
    assert.equal(await page.locator("#inbox-dialog").isVisible(), false);
    assert.equal(await page.locator("#inbox-history .inbox-message").count(), 0);
    assert.ok(db.requests.some((req) =>
      req.actor === 555 && req.path.includes("/conversations") && req.method === "GET"));
    assert.deepEqual(errors, []);
  });
});


test("History advances through 201 and 212 only after both are seen while the list fails", async () => {
  await withBackend(async ({ db, createPage, unreadFor }) => {
    db.messages = [incoming(201), ...Array.from({ length: 10 }, (_, index) => ({
      ...incoming(202 + index), direction: "outgoing", delivery_status: "sent",
      text: "Строка длинного ответа\n".repeat(12),
    }))];
    const { page } = await createPage(123, 390);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-message="211"]').waitFor();
    assert.equal(unreadFor(123, 11), 1);

    db.failList = true;
    db.messages.push(incoming(212));
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await page.locator('[data-inbox-message="212"]').waitFor();
    assert.equal(await page.locator(".inbox-unread-divider + article").getAttribute("data-inbox-message"),
      "201");
    assert.equal(db.requests.filter((entry) => entry.path.endsWith("/11/read")).length, 0);
    assert.equal(unreadFor(123, 11), 2);
    if (process.env.BROWSER_EVIDENCE_DIR) {
      await mkdir(screenshots, { recursive: true });
      await page.screenshot({ path: resolve(screenshots, "inbox-read-gap.png") });
    }

    const saved = page.waitForRequest((req) => req.method() === "POST" && req.url().endsWith("/11/read"));
    await page.locator('[data-inbox-message="201"]').scrollIntoViewIfNeeded();
    assert.equal((await saved).postDataJSON().last_read_message_id, 212);
    await page.waitForFunction(() => document.getElementById("inbox-unread").textContent === "0");
    assert.equal(await page.locator(".inbox-unread-divider").count(), 0);
    assert.equal(unreadFor(123, 11), 0);
    assert.equal(unreadFor(555, 11), 2);

    db.failList = false;
    await page.locator("#inbox-back").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").waitFor();
    await page.locator("#inbox-conversations .inbox-count").waitFor({ state: "detached" });
  });
});

test("Failed or superseded history cannot use fresh list data to advance the marker", async () => {
  await withBackend(async ({ db, createPage, unreadFor }) => {
    db.messages = [incoming(201), { ...incoming(202), direction: "outgoing",
      delivery_status: "sent", text: "Длинный ответ\n".repeat(110) }];
    const { page } = await createPage(123);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-message="202"]').waitFor();

    const historyUrl = /\/api\/admin\/conversations\/11\/messages\?/;
    const failHistory = (route) => route.fulfill({ json: { detail: "История недоступна" }, status: 500 });
    await page.route(historyUrl, failHistory);
    db.messages.push(incoming(212));
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await page.locator("#inbox-history-status").getByText(/Повторите загрузку/).waitFor();
    await page.locator('[data-inbox-message="201"]').scrollIntoViewIfNeeded();
    assert.equal(unreadFor(123, 11), 2);
    assert.equal(db.requests.filter((entry) => entry.path.endsWith("/11/read")).length, 0);
    await page.unroute(historyUrl, failHistory);

    let releaseResponse;
    const mayRespond = new Promise((resolve) => { releaseResponse = resolve; });
    let notifyStarted;
    const requested = new Promise((resolve) => { notifyStarted = resolve; });
    const delayHistory = async (route) => {
      notifyStarted();
      await mayRespond;
      await route.fulfill({ json: {
        items: [incoming(201), incoming(212)], next_cursor: null,
        last_read_message_id: null, first_unread_message_id: 201,
      } }).catch(() => {});
    };
    await page.route(historyUrl, delayHistory);
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await requested;
    try {
      await page.locator("#inbox-back").click();
      await page.locator("#inbox-conversations").getByText("Иван Иванов").click();
      await page.waitForFunction(() => document.getElementById("inbox-history-status").textContent === "Сообщений пока нет.");
    } finally {
      releaseResponse();
      await page.unroute(historyUrl, delayHistory);
    }
    assert.equal(await page.locator("#inbox-conversation-name").textContent(), "Иван Иванов");
    assert.equal(await page.locator("#inbox-messages article").count(), 0);
    assert.equal(unreadFor(123, 11), 2);

    await page.locator("#inbox-back").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-message="212"]').waitFor();
    await page.locator('[data-inbox-message="201"]').scrollIntoViewIfNeeded();
    await page.waitForFunction(() => document.getElementById("inbox-unread").textContent === "0");
    assert.equal(unreadFor(123, 11), 0);
  });
});

test("A second window reconciles a newer marker for the same admin on focus", async () => {
  await withBackend(async ({ db, createPage, unreadFor }) => {
    db.messages = [incoming(201), { ...incoming(211), direction: "outgoing",
      delivery_status: "sent", text: "Длинный ответ\n".repeat(110) }, incoming(212)];
    const { page: first } = await createPage(123);
    const { page: other } = await createPage(123);
    for (const page of [first, other]) {
      await page.locator("#inbox-open").click();
      await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
      await page.locator('[data-inbox-message="212"]').waitFor();
      assert.equal(await page.locator("#inbox-unread").textContent(), "2");
    }
    await first.bringToFront();
    await first.locator('[data-inbox-message="201"]').scrollIntoViewIfNeeded();
    await first.waitForFunction(() => document.getElementById("inbox-unread").textContent === "0");
    assert.equal(unreadFor(555, 11), 2);
    assert.equal(await other.locator("#inbox-unread").textContent(), "2");

    await other.bringToFront();
    // Headless Chromium gives separate browser contexts focus independently.
    await other.evaluate(() => window.dispatchEvent(new Event("focus")));
    await other.waitForFunction(() => document.getElementById("inbox-unread").textContent === "0");
    assert.equal(await other.locator(".inbox-unread-divider").count(), 0);
    assert.equal(unreadFor(555, 11), 2);
  });
});

test("More than 50 unread messages require continuous actual viewing; other admin is independent", async () => {
  await withBackend(async ({ db, createPage, unreadFor }) => {
    db.messages = Array.from({ length: 120 }, (_, index) => incoming(index + 1));
    const owner = await createPage(123, 390);
    const second = await createPage(555, 1280);
    const a = owner.page;
    await a.locator("#inbox-open").click();
    await a.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await a.locator("#inbox-history [data-inbox-message='120']").waitFor();
    assert.equal(await a.locator("#inbox-history .is-incoming").count(), 50);
    assert.equal(unreadFor(123, 11), 120);
    assert.equal(unreadFor(555, 11), 120);
    assert.equal(db.requests.filter((r) => r.path === "/api/admin/conversations/11/read").length, 0);

    const held = Promise.withResolvers();
    db.delayedHistoryPage = { before: "21", response: held.promise };
    const thirdPage = a.waitForRequest((request) => {
      const { pathname, searchParams } = new URL(request.url());
      return pathname === "/api/admin/conversations/11/messages" && searchParams.get("before") === "21";
    });
    try {
      await a.locator("#inbox-older").click();
      await a.locator("#inbox-history [data-inbox-message='21']").waitFor();
      assert.equal(unreadFor(123, 11), 120);
      // Crossing the scroll threshold can already have started the next page.
      await a.locator("#inbox-history").evaluate((history) => {
        history.scrollTop = 0;
        history.dispatchEvent(new Event("scroll"));
      });
      await thirdPage;
      assert.equal(await a.locator("#inbox-history .is-incoming").count(), 100);
      assert.equal(unreadFor(123, 11), 120);
      // Restore the viewport to message 21 before the oldest page is prepended.
      await a.locator("#inbox-history [data-inbox-message='21']").scrollIntoViewIfNeeded();
    } finally {
      held.resolve();
    }
    await a.locator("#inbox-history [data-inbox-message='1']").waitFor();
    assert.equal(await a.locator("#inbox-history .is-incoming").count(), 120);
    assert.equal(unreadFor(123, 11), 120,
      "Loading a page is not equivalent to viewing its messages");

    const readPath = "/api/admin/conversations/11/read";
    const firstRead = a.waitForResponse((response) =>
      new URL(response.url()).pathname === readPath && response.ok());
    await a.locator("#inbox-history [data-inbox-message='1']").scrollIntoViewIfNeeded();
    await a.waitForFunction(() => document.querySelector("#inbox-history").scrollTop < 60);
    const { unread_count: partialUnread, last_read_message_id: partialMarker } = await (await firstRead).json();
    assert.ok(partialUnread > 0 && partialUnread < 120,
      "Reading only the first page must leave later messages unread");
    await a.locator(`.inbox-unread-divider + [data-inbox-message="${partialMarker + 1}"]`)
      .waitFor({ state: "attached" });
    assert.equal(unreadFor(555, 11), 120);

    await a.clock.install();
    await a.evaluate((path) => {
      const fetch = window.fetch;
      window.__jumpReadAttempts = [];
      window.fetch = (url, options) => {
        if (url === path && options?.method === "POST") {
          window.__jumpReadAttempts.push(JSON.parse(options.body).last_read_message_id);
        }
        return fetch(url, options);
      };
    }, readPath);
    await a.locator("#inbox-history [data-inbox-message='120']").scrollIntoViewIfNeeded();
    await a.waitForFunction(() => {
      const history = document.querySelector("#inbox-history");
      return history.scrollHeight - history.clientHeight - history.scrollTop < 20;
    });
    await a.locator("#inbox-history").dispatchEvent("scroll");
    // Observe client calls through a virtual second of deferred scroll work before viewing the middle.
    await a.clock.runFor(1000);
    assert.deepEqual(await a.evaluate(() => window.__jumpReadAttempts), [],
      "Jumping to the newest message cannot skip the unviewed middle");
    assert.equal(unreadFor(123, 11), partialUnread);
    assert.equal(unreadFor(555, 11), 120);

    await a.evaluate(async () => {
      const list = document.getElementById("inbox-history");
      const step = Math.max(40, list.clientHeight / 3);
      for (let top = 0; top <= list.scrollHeight + step; top += step) {
        list.scrollTop = top;
        list.dispatchEvent(new Event("scroll"));
        await new Promise(requestAnimationFrame);
      }
      list.scrollTop = list.scrollHeight;
      list.dispatchEvent(new Event("scroll"));
    });
    await a.waitForFunction(() => document.querySelector("#inbox-unread").textContent === "0");
    assert.equal(unreadFor(123, 11), 0);
    assert.equal(unreadFor(555, 11), 120);
    assert.equal(await second.page.locator("#inbox-unread").innerText(), "99+");
    assert.deepEqual(owner.errors, []);
    assert.deepEqual(second.errors, []);
  });
});

test("Late conversation creation cannot replace a manually selected chat and draft", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page, errors } = await createPage(123);
    const held = Promise.withResolvers();
    db.delayedOpen = { userId: 3, response: held.promise };
    // Let this fixture finish the POST after the client requests cancellation
    // so the test exercises the stale-result guard as well as the abort.
    await page.evaluate(() => {
      const fetch = window.fetch;
      window.fetch = (url, options) => {
        if (url === "/api/admin/conversations" && options?.method === "POST") {
          window.__lateOpenSignal = options.signal;
          return fetch(url, { ...options, signal: undefined });
        }
        return fetch(url, options);
      };
    });
    await page.locator('[data-mobile-view="users"]').click();
    assert.equal(await page.locator("[data-inbox-write]").count(), 0);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-new").click();
    const openStarted = page.waitForRequest((request) =>
      new URL(request.url()).pathname === "/api/admin/conversations" && request.method() === "POST");
    try {
      await page.locator("#inbox-new-users [data-inbox-new-user='3']").click();
      await openStarted;
      await page.locator("#inbox-new-screen").waitFor();
      await page.locator("#inbox-back").click();
      await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
      await page.locator("#inbox-history [data-inbox-message='202']").waitFor();
      await page.locator("#inbox-text").fill("Черновик выбранного диалога");
      assert.equal(await page.evaluate(() => window.__lateOpenSignal?.aborted), true);
    } finally {
      held.resolve();
    }
    await waitForResponseCheckpoint(page, "late-open");
    assert.equal(await page.locator("#inbox-conversation-name").innerText(), "Анна Петрова");
    assert.equal(await page.locator("#inbox-text").inputValue(), "Черновик выбранного диалога");
    assert.equal(await page.locator("#inbox-dialog").isVisible(), true);
    assert.deepEqual(errors, []);
  });
});

test("SSE reconnects after short failures and refetches current admin state", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page, errors } = await createPage(123);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.waitForFunction(() => window.__sse?.length === 1);
    await page.evaluate(() => window.__sse.at(-1).onerror());
    await page.waitForFunction(() => window.__sse?.length === 2, null, { timeout: 5000 });
    db.messages.push(incoming(203));
    db.users[0].full_name = "Анна Обновлённая";
    const refresh = ["/api/admin/payouts", "/api/admin/users", "/api/admin/study-groups"].map(
      (path) => page.waitForResponse((response) =>
        new URL(response.url()).pathname === path &&
        response.request().headers()["x-telegram-init-data"] === "admin:123" &&
        response.ok(),
      ),
    );
    await page.evaluate(() => window.__sse.at(-1).onerror());
    await page.waitForFunction(() => window.__sse?.length === 3, null, { timeout: 8000 });
    await Promise.all(refresh);
    await page.locator("#inbox-history [data-inbox-message='203']").waitFor();
    await page.waitForFunction(async () => {
      const { state } = await import("/miniapp/js/store.js");
      return state.users.some((user) => user.full_name === "Анна Обновлённая");
    });
    assert.equal(await page.evaluate(() => window.__sse.at(-1).readyState), 1);
    assert.equal(db.requests.filter((r) => r.path === "/api/admin/events-token").length, 3);
    assert.deepEqual(errors, []);
  });
});


test("SSE reconnect discards stale payout pages and supports loading older payouts again", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.payouts = Array.from({ length: 201 }, (_, index) => draftPayout(201 - index));
    const { page, errors } = await createPage(123);
    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('.payout-row[data-payout-id="201"]').click();
    const currentPayout = page.locator("#history-current-context");
    await currentPayout.getByText("Текущая: #201").waitFor();
    const loadMore = page.getByRole("button", { name: "Загрузить ещё выплаты" });
    const removed = page.locator('.payout-row[data-payout-id="101"]');
    await loadMore.click();
    await removed.waitFor();

    let releaseOlder;
    let markOlderStarted;
    const olderStarted = new Promise((resolve) => { markOlderStarted = resolve; });
    const olderGate = new Promise((resolve) => { releaseOlder = resolve; });
    await page.route(/\/api\/admin\/payouts\?.*before_id=2$/, async (route) => {
      markOlderStarted();
      await olderGate;
      return route.fallback();
    }, { times: 1 });
    const loadOlder = page.evaluate(async () => {
      const { loadPayouts } = await import("/miniapp/js/api.js");
      await loadPayouts({ loadMore: true });
    });
    try {
      await olderStarted;
      db.payouts = db.payouts.filter((item) => item.id !== 101);
      await page.waitForFunction(() => window.__sse?.length === 1);
      await page.evaluate(() => window.__sse.at(-1).onerror());
      await removed.waitFor({ state: "detached" });
    } finally {
      releaseOlder();
    }
    await loadOlder;
    assert.equal(await page.locator(".payout-row").count(), 100);
    await currentPayout.getByText("Текущая: #201").waitFor();
    await loadMore.click();
    await page.locator('.payout-row[data-payout-id="100"]').waitFor();
    assert.equal(await removed.count(), 0);
    assert.deepEqual(errors, []);
  });
});


for (const update of ["explicit history refresh", "payout deletion event"]) {
  test(`SSE recovery rereads payout history after ${update}`, { timeout: 20000 }, async () => {
    await withBackend(async ({ db, createPage }) => {
      db.payouts = [draftPayout(24), draftPayout(23)];
      const { page, errors } = await createPage(123);
      await page.locator('[data-mobile-view="payouts"]').click();
      const oldPayout = page.locator('.payout-row[data-payout-id="23"]');
      await oldPayout.waitFor();
      await page.waitForFunction(() => window.__sse?.length === 1);

      let markRecoveryStarted;
      let releaseRecovery;
      const recoveryStarted = new Promise((resolve) => { markRecoveryStarted = resolve; });
      const recoveryGate = new Promise((resolve) => { releaseRecovery = resolve; });
      await page.route(/\/api\/admin\/payouts\?limit=100$/, async (route) => {
        const response = JSON.stringify(db.payouts);
        markRecoveryStarted();
        await recoveryGate;
        return route.fulfill({ contentType: "application/json", body: response });
      }, { times: 1 });
      try {
        await page.evaluate(() => window.__sse.at(-1).onerror());
        await recoveryStarted;
        db.payouts.unshift(draftPayout(25));
        if (update === "explicit history refresh") {
          await page.evaluate(async () => {
            const { loadPayouts } = await import("/miniapp/js/api.js");
            window.__explicitRefresh = loadPayouts({ silent: true });
          });
        } else {
          db.payouts = db.payouts.filter((item) => item.id !== 23);
          await page.evaluate(() => window.__sse.at(-1).emit("payouts_changed", {
            payout_id: 23, reason: "delete_payout",
          }));
          await page.waitForFunction(async () => {
            const { state } = await import("/miniapp/js/store.js");
            return !state.payouts.some((payout) => Number(payout.id) === 23);
          });
        }
      } finally {
        releaseRecovery();
      }
      if (update === "explicit history refresh") await page.evaluate(() => window.__explicitRefresh);
      await page.locator('.payout-row[data-payout-id="25"]').waitFor();
      if (update === "payout deletion event") assert.equal(await oldPayout.count(), 0);
      assert.deepEqual(errors, []);
    });
  });
}


test("SSE reconnect clears a selected payout deleted by another admin", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.payouts.push(draftPayout(42));
    const { page, errors } = await createPage(123);
    const { page: otherAdmin } = await createPage(555);
    await page.locator('[data-mobile-view="payouts"]').click();
    await page.locator('.payout-row[data-payout-id="42"]').click();
    const currentPayout = page.locator("#history-current-context");
    await currentPayout.getByText("Текущая: #42").waitFor();
    assert.equal(await currentPayout.locator('[data-action="delete-payout"]').count(), 0);
    await page.waitForFunction(() => window.__sse?.length === 1);

    let resumeReconnect;
    const waitForDelete = new Promise((resolve) => { resumeReconnect = resolve; });
    await page.route("**/api/admin/events-token", async (route) => {
      await waitForDelete;
      return route.fallback();
    }, { times: 1 });
    const missingPayout = page.waitForResponse((response) =>
      new URL(response.url()).pathname === "/api/admin/payouts/42" && response.status() === 404,
    );
    try {
      await page.evaluate(() => window.__sse.at(-1).onerror());
      assert.equal(await otherAdmin.evaluate(async () => {
        // An older client can still hide a draft while this tab is offline.
        const { state } = await import("/miniapp/js/store.js");
        return (await fetch("/api/admin/payouts/42?expected_status=draft", {
          method: "DELETE", headers: { "X-Telegram-Init-Data": state.initData },
        })).ok;
      }), true);
    } finally {
      resumeReconnect();
    }
    await missingPayout;
    await currentPayout.waitFor({ state: "hidden", timeout: 5000 });
    assert.equal(await currentPayout.locator('[data-action="delete-payout"]').count(), 0);
    assert.deepEqual(await page.evaluate(async () => {
      const { state } = await import("/miniapp/js/store.js");
      return [state.selectedPayoutId, state.selectedPayoutDetail, state.loading.recipients];
    }), [null, null, false]);
    assert.deepEqual(errors, []);
  });
});

test("SSE users refresh clears loading left by a superseded request", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page, errors } = await createPage(123);
    await page.locator('[data-mobile-view="users"]').click();
    await page.locator("#users-list").getByText("Анна Петрова").waitFor();
    await page.waitForFunction(() => window.__sse?.length === 1);

    let releaseOriginal;
    let requestStarted;
    const originalStarted = new Promise((resolve) => { requestStarted = resolve; });
    const hold = new Promise((resolve) => { releaseOriginal = resolve; });
    await page.route("**/api/admin/users?*", async (route) => {
      requestStarted(route.request());
      await hold;
      return route.fulfill({
        json: { items: [{ id: 1, full_name: "Анна Устаревшая" }], offset: 0, has_more: false },
      });
    }, { times: 1 });
    try {
      await page.locator("#users-search").fill("Анна");
      const originalRequest = await originalStarted;
      assert.match(await page.locator("#users-state").innerText(), /Загрузка пользователей/);
      db.users[0].full_name = "Анна Обновлённая";
      const refreshed = page.waitForResponse((response) =>
        new URL(response.url()).pathname === "/api/admin/users" &&
        response.request() !== originalRequest && response.ok(),
      );
      await page.evaluate(() => window.__sse.at(-1).onerror());
      await refreshed;
      const original = page.waitForResponse((response) => response.request() === originalRequest);
      releaseOriginal();
      await (await original).finished();
      await page.locator("#users-list").getByText("Анна Обновлённая").waitFor({ timeout: 5000 });
      assert.doesNotMatch(await page.locator("#users-state").innerText(), /Загрузка пользователей/);
      assert.equal(await page.locator("#users-list").getByText("Анна Устаревшая").count(), 0);
      assert.equal(await page.evaluate(async () => {
        const { state } = await import("/miniapp/js/store.js");
        return state.loading.users;
      }), false);
      assert.deepEqual(errors, []);
    } finally {
      releaseOriginal();
    }
  });
});

test("Both personal inbox filters fit the default group label at 320px", async () => {
  await withBackend(async ({ createPage }) => {
    const { page } = await createPage(123, 320);
    await page.locator("#inbox-open").click();
    for (const id of ["inbox-group", "inbox-new-group"]) {
      const layout = await page.locator("#" + id).evaluate((select) => {
        const input = select.parentElement.querySelector("input");
        const style = getComputedStyle(select);
        const context = document.createElement("canvas").getContext("2d");
        context.font = style.font;
        const label = select.selectedOptions[0].textContent;
        const width = context.measureText(label).width;
        // Reserve room for Chromium's native select arrow.
        const available = select.clientWidth - parseFloat(style.paddingLeft) -
          parseFloat(style.paddingRight) - 20;
        return { label, width, available, selectHeight: select.offsetHeight, inputHeight: input.offsetHeight };
      });
      assert.equal(layout.label, "Все группы");
      assert.ok(layout.width <= layout.available, JSON.stringify(layout));
      assert.equal(layout.selectHeight, layout.inputHeight);
      assert.ok(layout.selectHeight >= 44);
      if (id === "inbox-group") await page.locator("#inbox-new").click();
    }
    assert.equal(await page.locator("#inbox-title").evaluate((title) =>
      title.scrollWidth <= title.clientWidth), true);
  });
});

test("Long names stay distinguishable in the picker and an open dialog at 320px", async () => {
  await withBackend(async ({ db, createPage }) => {
    const prefix = "ДлиннаяСинтетическаяФамилия".repeat(4);
    const candidates = [
      { id: 4, full_name: prefix + " Анна Первая", study_group: null },
      { id: 5, full_name: prefix + " Мария Вторая", study_group: null },
    ];
    db.users.push(...candidates);
    const { page, errors } = await createPage(123, 320);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-new").click();
    const search = page.locator("#inbox-new-search");
    assert.equal(await search.evaluate((input) => {
      const style = getComputedStyle(input);
      const canvas = document.createElement("canvas").getContext("2d");
      canvas.font = style.font;
      const available = input.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
      return canvas.measureText(input.placeholder).width <= available;
    }), true);
    await search.fill("Длинная");

    // The distinguishing suffix must be painted within its container, including at the narrowest width.
    const suffixFits = (node) => {
      const lastText = node.lastChild;
      const suffix = document.createRange();
      suffix.setStart(lastText, lastText.length - 6);
      suffix.setEnd(lastText, lastText.length);
      const bounds = node.getBoundingClientRect();
      const rects = [...suffix.getClientRects()];
      return rects.length > 0 && rects.every((rect) =>
        rect.left >= bounds.left - 1 && rect.right <= bounds.right + 1 &&
        rect.top >= bounds.top - 1 && rect.bottom <= bounds.bottom + 1);
    };
    const header = page.locator(".inbox-panel-header");
    const headerHeight = await header.evaluate((node) => node.offsetHeight);
    for (const candidate of candidates) {
      const row = page.getByRole("button", { name: candidate.full_name, exact: true });
      await row.waitFor();
      assert.equal(await row.locator("strong").evaluate(suffixFits), true);
    }
    for (const candidate of candidates) {
      await page.getByRole("button", { name: candidate.full_name, exact: true }).click();
      const name = page.getByRole("heading", { name: candidate.full_name, exact: true });
      await name.waitFor();
      assert.equal(await name.evaluate(suffixFits), true);
      assert.equal(await header.evaluate((node) => node.offsetHeight), headerHeight);
      assert.equal(await page.locator("#inbox-text").isVisible(), true);
      await page.locator("#inbox-back").click();
      await page.locator("#inbox-new").click();
      await search.fill("Длинная");
    }
    assert.deepEqual(errors, []);
  });
});

test("New dialog search is paginated and isolated from payout selection", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.users.push(...Array.from({ length: 120 }, (_, index) => ({
      id: index + 10, full_name: "Участник " + String(index + 1).padStart(3, "0"),
      study_group: index % 2 === 0 ? { id: 9, code: "Г-9" } : null,
    })));
    const { page, errors } = await createPage(123, 390);
    await page.evaluate(async () => {
      const { state } = await import("/miniapp/js/store.js");
      state.selectedPayoutId = 71;
      state.selectedUsers = new Set([1, 2]);
      state.selectedUsersByPayout.set(71, new Set([1, 2]));
    });
    await page.locator("#inbox-open").click();
    await page.getByRole("button", { name: "Начать диалог" }).click();
    await page.waitForFunction(() => document.querySelectorAll(".inbox-new-user").length === 50);
    await page.locator("#inbox-new-more").click();
    await page.waitForFunction(() => document.querySelectorAll(".inbox-new-user").length === 100);
    await page.locator("#inbox-new-more").click();
    await page.waitForFunction(() => document.querySelectorAll(".inbox-new-user").length === 123);
    assert.equal(await page.locator("#inbox-new-more").isVisible(), false);
    assert.ok(db.requests.some((request) => request.path === "/api/admin/users" &&
      request.query.includes("registered_only=true") &&
      request.query.includes("offset=100")));

    await page.locator("#inbox-new-group").selectOption("9");
    await page.waitForFunction(() => document.querySelectorAll(".inbox-new-user").length === 50);
    assert.ok(await page.locator("#inbox-new-users").getByText("Анна Петрова").count() === 1);
    await page.locator("#inbox-new-group").selectOption("");
    await page.locator("#inbox-new-search").fill("Новый Пользователь");
    await page.waitForFunction(() => document.querySelectorAll("#inbox-new-users .inbox-new-user").length === 1);
    assert.equal(await page.locator(".inbox-new-user").count(), 1);
    await page.locator("[data-inbox-new-user='3']").click();
    await page.locator("#inbox-conversation-name").getByText("Новый Пользователь").waitFor();
    await page.waitForFunction(() => document.getElementById("inbox-history-status").textContent === "Сообщений пока нет.");

    await page.locator("#inbox-text").fill("Личный ответ");
    await page.locator("#inbox-composer button[type=submit]").click();
    await page.locator("#inbox-history").getByText("Личный ответ", { exact: true }).waitFor();
    assert.equal(db.requests.filter((request) =>
      request.method === "POST" && request.path.endsWith("/messages")).length, 1);
    assert.equal(db.requests.some((request) => request.path.includes("/message-campaigns")), false);
    assert.deepEqual(await page.evaluate(async () => {
      const { state } = await import("/miniapp/js/store.js");
      return [state.selectedPayoutId, [...state.selectedUsers], [...state.selectedUsersByPayout.get(71)]];
    }), [71, [1, 2], [1, 2]]);
    assert.equal(await page.locator("[data-inbox-write]").count(), 0);
    assert.equal(await page.locator("[data-mobile-view]").count(), 4);
    assert.deepEqual(errors, []);
  });
});


test("Upward scrolling loads older messages without jumping to the newest", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.messages = Array.from({ length: 130 }, (_, index) => incoming(index + 1));
    const { page, errors } = await createPage(123, 390);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator("#inbox-history [data-inbox-message='130']").waitFor();
    assert.equal(await page.locator("#inbox-history .is-incoming").count(), 50);
    await page.evaluate(() => {
      const list = document.getElementById("inbox-history");
      list.scrollTop = 0;
      list.dispatchEvent(new Event("scroll"));
    });
    await page.locator("#inbox-history [data-inbox-message='31']").waitFor();
    assert.equal(await page.locator("#inbox-history .is-incoming").count(), 100);
    const restored = await page.locator("#inbox-history").evaluate((list) => list.scrollTop);
    assert.ok(restored > 0, "Earlier page should not reset scroll position to the start");
    await page.evaluate(() => {
      const list = document.getElementById("inbox-history");
      list.scrollTop = 0;
      list.dispatchEvent(new Event("scroll"));
    });
    await page.locator("#inbox-history [data-inbox-message='1']").waitFor();
    assert.equal(await page.locator("#inbox-history .is-incoming").count(), 130);
    assert.equal(await page.locator("#inbox-older").isVisible(), false);
    assert.deepEqual(errors, []);
  });
});


test("Authorized photo, document and voice stay in history after reload, faults and revocation", async () => {
  await withBackend(async ({ db, createPage }) => {
    const image = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScL1swAAAABJRU5ErkJggg==", "base64");
    const mediaMessage = (id, kind, caption, attachment, reply = null) => ({
      id, conversation_id: 11, direction: "incoming", kind, text: null, caption,
      created_at: "2026-11-15T13:00:00Z", author_admin_telegram_id: null,
      telegram_message_id: id + 100, reply_to_telegram_message_id: reply,
      delivery_status: null, delivery_error_code: null, attachment: { kind, ...attachment, available: true },
    });
    db.messages.push(
      mediaMessage(203, "photo", "Фотография с подписью",
        { filename: null, size: image.length, width: 1, height: 1, mime_type: "image/jpeg" }, 301),
      mediaMessage(204, "document", "Документ в истории",
        { filename: "план.pdf", size: 26, mime_type: "application/pdf" }),
      mediaMessage(205, "voice", null,
        { filename: null, size: 25, mime_type: "audio/ogg", duration: 8 }),
    );
    Object.assign(db.messages.find((message) => message.id === 205), {
      direction: "outgoing", author_admin_telegram_id: 123, delivery_status: "sent",
    });
    db.media.set(203, { type: "image/jpeg", content: image });
    db.media.set(204, { type: "application/octet-stream", content: Buffer.from("%PDF-1.7\nTest page\n%%EOF\n") });
    const voice = await readFile(new URL("../fixtures/short-silence.ogg", import.meta.url));
    db.media.set(205, { type: "audio/ogg", content: voice });

    const { page, errors } = await createPage(123, 390);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-message="203"]').waitFor({ state: "attached" });
    await page.evaluate(() => document.querySelector('[data-inbox-message="203"]')?.scrollIntoView({ block: "center" }));
    await page.locator('[data-inbox-photo="203"][src^="blob:"]').waitFor();
    assert.match(await page.locator('[data-inbox-message="203"]').innerText(), /Фотография с подписью/);
    assert.match(await page.locator('[data-inbox-message="204"]').innerText(), /план.pdf/);
    assert.equal(await page.locator('[data-inbox-jump="201"]').count(), 1);
    await page.locator('[data-inbox-jump="201"]').click();
    assert.equal(await page.locator('[data-inbox-message="201"]').evaluate(
      (node) => document.activeElement === node), true);
    await page.locator('[data-inbox-view-photo="203"]').click();
    await page.locator("#inbox-photo-viewer").waitFor({ state: "visible" });
    assert.match(await page.locator("#inbox-photo-full").getAttribute("src"), /^blob:/);
    await page.locator("#inbox-photo-close").click();

    db.mediaFaults.set(204, 502);
    await page.locator('[data-inbox-download="204"]').click();
    await page.locator('[data-inbox-message="204"] .inbox-media-error').waitFor();
    assert.match(await page.locator('[data-inbox-message="204"]').innerText(), /Документ в истории/);
    db.mediaFaults.delete(204);
    const downloaded = page.waitForEvent("download");
    await page.locator('[data-inbox-reload-media="204"]').click();
    const result = await downloaded;
    assert.equal(result.suggestedFilename(), "план.pdf");
    await page.locator('[data-inbox-message="204"] .inbox-media-error').waitFor({ state: "detached" });
    const loadVoice = page.getByRole("button", { name: /Голосовое сообщение/ });
    const audio = page.locator('[data-inbox-audio-player="205"][src^="blob:"]');
    const voiceMessage = page.locator('[data-inbox-message="205"]');
    const widths = [320, 390, 768, 1280];
    const setVoiceViewport = async (width) => {
      await page.setViewportSize({ width, height: 844 });
      await page.evaluate(() => {
        for (const cb of window.Telegram.WebApp.__callbacks.viewportChanged || []) cb();
      });
    };
    const voiceSizes = async (control) => {
      const bubble = await voiceMessage.boundingBox();
      const media = await control.boundingBox();
      return { bubble: bubble.width, control: media.width, height: media.height };
    };
    const unloaded = [];
    for (const width of widths) {
      await setVoiceViewport(width);
      unloaded.push(await voiceSizes(loadVoice));
    }
    await setVoiceViewport(390);
    let markKeyboardVoiceStarted;
    let releaseKeyboardVoice;
    const keyboardVoiceStarted = new Promise((resolve) => { markKeyboardVoiceStarted = resolve; });
    const keyboardVoiceGate = new Promise((resolve) => { releaseKeyboardVoice = resolve; });
    await page.route("**/api/admin/chat-messages/205/attachment", async (route) => {
      markKeyboardVoiceStarted();
      await keyboardVoiceGate;
      return route.fallback();
    }, { times: 1 });
    try {
      await page.waitForFunction(() => window.__sse?.length === 1);
      await loadVoice.press("Enter");
      await keyboardVoiceStarted;
      db.messages.push({
        ...incoming(206), direction: "outgoing", author_admin_telegram_id: 555,
        text: "Другой администратор", delivery_status: "sent",
      });
      await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
      await voiceMessage.getByText("Администратор 1", { exact: true }).waitFor();
      assert.equal(await loadVoice.evaluate((node) => document.activeElement === node), true);
    } finally {
      releaseKeyboardVoice();
    }
    await audio.waitFor();
    assert.equal(await audio.evaluate((node) => document.activeElement === node), true);
    assert.equal(await audio.evaluate((node) => node.paused), true);
    for (const theme of ["light", "dark"]) {
      await page.evaluate((theme) => {
        window.Telegram.WebApp.colorScheme = theme;
        for (const cb of window.Telegram.WebApp.__callbacks.themeChanged || []) cb();
      }, theme);
      assert.equal(await audio.evaluate((node) => getComputedStyle(node).outlineStyle), "solid");
      await mkdir(screenshots, { recursive: true });
      await page.screenshot({ path: resolve(screenshots, `inbox-voice-focus-${theme}.png`) });
    }
    for (const [index, width] of widths.entries()) {
      await setVoiceViewport(width);
      const loaded = await voiceSizes(audio);
      assert.deepEqual(loaded, unloaded[index], `Voice dimensions at ${width}px`);
      assert.ok(loaded.control >= 200 && loaded.control <= 265, `Usable player at ${width}px`);
    }
    await setVoiceViewport(390);
    await page.evaluate(async () => {
      const audio = document.querySelector('[data-inbox-audio-player="205"]');
      window.__playingVoice = audio;
      await audio.play();
    });
    await page.waitForFunction(() => window.__playingVoice.currentTime > 0.2);
    const updatedText = "Уточнение от другого администратора";
    db.messages.find((message) => message.id === 206).text = updatedText;
    const refetch = page.waitForResponse((response) =>
      response.url().includes("/api/admin/conversations/11/messages?") && response.request().method() === "GET");
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await refetch;
    await page.locator('[data-inbox-message="206"]').getByText(updatedText, { exact: true }).waitFor();
    const afterVoiceRefetch = await page.evaluate(() => window.__playingVoice.currentTime);
    await page.waitForFunction((previousTime) => window.__playingVoice.currentTime > previousTime, afterVoiceRefetch);
    assert.deepEqual(await page.evaluate((previousTime) => ({
      sameElement: window.__playingVoice === document.querySelector('[data-inbox-audio-player="205"]'),
      playing: !window.__playingVoice.paused,
      progressed: window.__playingVoice.currentTime > previousTime,
    }), afterVoiceRefetch), { sameElement: true, playing: true, progressed: true });

    for (const theme of ["light", "dark"]) {
      await page.evaluate((value) => {
        window.Telegram.WebApp.colorScheme = value;
        for (const cb of window.Telegram.WebApp.__callbacks.themeChanged || []) cb();
      }, theme);
      for (const width of [320, 390, 768, 1280]) {
        await page.setViewportSize({ width, height: 844 });
        await page.evaluate(() => {
          window.Telegram.WebApp.viewportHeight = 844;
          for (const cb of window.Telegram.WebApp.__callbacks.viewportChanged || []) cb();
        });
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
        assert.ok(await page.locator("#inbox-send").evaluate((node) => node.getBoundingClientRect().height >= 44));
        await mkdir(screenshots, { recursive: true });
        await page.screenshot({ path: resolve(screenshots, "inbox-media-" + theme + "-" + width + ".png") });
      }
    }
    assert.equal(await page.locator('[data-inbox-write]').count(), 0);
    assert.equal(await page.locator('[data-mobile-view]').count(), 4);
    assert.equal(await page.evaluate(() => !!document.querySelector('[src*="api.telegram.org"]')), false);
    assert.equal(await page.locator("#inbox-messages").getAttribute("data-telegram-file-id"), null);

    db.messages.find((message) => message.id === 205).caption = "Слышу сообщение";
    await page.reload();
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await voiceMessage.getByText("Слышу сообщение").waitFor();
    await page.locator('[data-inbox-message="203"]').waitFor({ state: "attached" });
    await page.evaluate(() => document.querySelector('[data-inbox-message="203"]')?.scrollIntoView({ block: "center" }));
    await page.locator('[data-inbox-photo="203"][src^="blob:"]').waitFor();
    let markVoiceStarted;
    let releaseVoice;
    const voiceStarted = new Promise((resolve) => { markVoiceStarted = resolve; });
    const voiceGate = new Promise((resolve) => { releaseVoice = resolve; });
    await page.route("**/api/admin/chat-messages/205/attachment", async (route) => {
      markVoiceStarted();
      await voiceGate;
      return route.fallback();
    }, { times: 1 });
    const composer = page.locator("#inbox-text");
    try {
      await loadVoice.press("Space");
      await voiceStarted;
      await composer.fill("Черновик");
    } finally {
      releaseVoice();
    }
    await audio.waitFor();
    assert.equal(await composer.evaluate((node) => document.activeElement === node), true);
    assert.equal(await composer.inputValue(), "Черновик");

    db.mediaFaults.set(205, 415);
    await page.locator("#inbox-back").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await loadVoice.press("Enter");
    const retryVoice = page.locator('[data-inbox-reload-media="205"]');
    await retryVoice.waitFor();
    assert.match(await page.locator('[data-inbox-message="205"]').innerText(), /Формат файла не поддерживается/);
    assert.equal(await retryVoice.evaluate((node) => document.activeElement === node), true);
    db.mediaFaults.set(205, 502);
    await page.keyboard.press("Space");
    await voiceMessage.getByText(/Приложение временно недоступно/).waitFor();
    assert.equal(await retryVoice.evaluate((node) => document.activeElement === node), true);
    db.mediaFaults.delete(205);
    await page.keyboard.press("Enter");
    await audio.waitFor();
    assert.equal(await audio.evaluate((node) => document.activeElement === node && node.paused), true);

    const other = await createPage(555, 390);
    const photoPath = "/api/admin/chat-messages/203/attachment";
    const documentPath = "/api/admin/chat-messages/204/attachment";
    // Let background media reach the mock after revocation is armed for the document.
    let releasePhoto;
    const photoGate = new Promise((resolve) => { releasePhoto = resolve; });
    await other.page.route(`**${photoPath}`, async (route) => {
      await photoGate;
      return route.fallback();
    }, { times: 1 });
    try {
      await other.page.locator("#inbox-open").click();
      const photoRequested = other.page.waitForRequest((request) => new URL(request.url()).pathname === photoPath);
      await other.page.locator("#inbox-conversations").getByText("Анна Петрова").click();
      await other.page.locator('[data-inbox-download="204"]').waitFor();
      await other.page.locator('[data-inbox-message="203"]')
        .evaluate((node) => node.scrollIntoView({ block: "center" }));
      await photoRequested;
      db.revokeOnMediaGet.set(555, 204);
      const photoResponse = other.page.waitForResponse((response) => new URL(response.url()).pathname === photoPath);
      releasePhoto();
      assert.equal((await photoResponse).status(), 200, "Background photo must keep access until document download");
    } finally {
      releasePhoto();
    }
    const documentResponse = other.page.waitForResponse((response) =>
      new URL(response.url()).pathname === documentPath && response.request().method() === "GET");
    // A 403 closes inbox immediately; bypass Playwright actionability retries on detached DOM.
    await other.page.locator('[data-inbox-download="204"]').dispatchEvent("click");
    assert.equal((await documentResponse).status(), 403);
    await other.page.locator("#inbox-dialog").waitFor({ state: "hidden" });
    assert.equal(await other.page.locator("#inbox-open").isVisible(), false);
    assert.ok(db.requests.some((request) =>
      request.path === documentPath && request.method === "GET" && request.actor === 555));
    assert.deepEqual(errors, []);
    assert.deepEqual(other.errors, []);
  });
});


test("Long photo history evicts offscreen Blob URLs and reloads them on demand", async () => {
  await withBackend(async ({ db, createPage }) => {
    const jpeg = Buffer.from(
      "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAA0JCgsKCA0LCgsODg0PEyAVExISEyccHhcgLikxMC4pLSwzOko+MzZGNywtQFdBRkxOUlNSMj5aYVpQYEpRUk//2wBDAQ4ODhMREyYVFSZPNS01T09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT0//wAARCAACAAIDASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAb/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/8QAFQEBAQAAAAAAAAAAAAAAAAAABAb/xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oADAMBAAIRAxEAPwCQAV4T/9k=",
      "base64",
    );
    const payload = Buffer.concat([jpeg, Buffer.alloc(6 * 1024 * 1024)]);
    const photoIds = Array.from({ length: 36 }, (_, index) => index + 300);
    for (const id of photoIds) {
      db.messages.push({
        ...incoming(id), kind: "photo", text: null, caption: "Фото " + id,
        attachment: { kind: "photo", filename: "photo.jpg", mime_type: "image/jpeg",
          size: payload.length, available: true },
      });
      db.media.set(id, { type: "image/jpeg", content: payload });
    }
    const { page, errors } = await createPage(123, 390);
    await page.evaluate(() => {
      const create = URL.createObjectURL.bind(URL);
      const revoke = URL.revokeObjectURL.bind(URL);
      window.__blobStats = { alive: new Map(), created: 0, revoked: 0 };
      URL.createObjectURL = (blob) => {
        const url = create(blob);
        window.__blobStats.alive.set(url, blob.size);
        window.__blobStats.created++;
        return url;
      };
      URL.revokeObjectURL = (url) => {
        window.__blobStats.alive.delete(url);
        window.__blobStats.revoked++;
        return revoke(url);
      };
    });
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-message="335"]').waitFor({ state: "attached" });

    for (const id of photoIds.slice(0, 16)) {
      await page.evaluate((messageId) => {
        const row = document.querySelector('[data-inbox-message="' + messageId + '"]');
        row?.scrollIntoView({ block: "center" });
      }, id);
      await page.waitForFunction((messageId) =>
        !!document.querySelector('[data-inbox-photo="' + messageId + '"][src^="blob:"]'), id);
    }
    const result = await page.evaluate(() => {
      const stats = window.__blobStats;
      return {
        count: stats.alive.size,
        bytes: [...stats.alive.values()].reduce((sum, size) => sum + size, 0),
        created: stats.created,
        revoked: stats.revoked,
      };
    });
    assert.ok(result.created >= 16, "Media was loaded as it entered the viewport");
    assert.ok(result.revoked > 0, "Offscreen photos must be released");
    assert.ok(result.count <= 8, "Media cache must cap the number of Blob URLs");
    assert.ok(result.bytes <= 32 * 1024 * 1024,
      "Media cache must stay within the byte budget: " + JSON.stringify(result));

    const before = db.requests.filter((request) =>
      request.path === "/api/admin/chat-messages/300/attachment").length;
    await page.evaluate(() =>
      document.querySelector('[data-inbox-message="300"]')?.scrollIntoView({ block: "center" }));
    await page.waitForFunction(() =>
      !!document.querySelector('[data-inbox-photo="300"][src^="blob:"]'));
    assert.ok(db.requests.filter((request) =>
      request.path === "/api/admin/chat-messages/300/attachment").length > before,
      "Evicted photos must be downloadable again");

    await page.locator('[data-inbox-view-photo="300"]').click();
    await page.locator("#inbox-photo-viewer").waitFor({ state: "visible" });
    const viewerUrl = await page.locator("#inbox-photo-full").getAttribute("src");
    await page.evaluate(() => {
      const list = document.getElementById("inbox-history");
      list.scrollTop = list.scrollHeight;
      list.dispatchEvent(new Event("scroll"));
    });
    assert.equal(await page.evaluate((url) => window.__blobStats.alive.has(url), viewerUrl),
      true, "Open photo viewer must retain its Blob URL");
    await page.locator("#inbox-photo-close").click();
    await page.locator("#inbox-back").click();
    assert.equal(await page.evaluate(() => window.__blobStats.alive.size), 0);
    assert.deepEqual(errors, []);
  });
});

test("Attachment control shows keyboard focus and opens the file chooser", async () => {
  await withBackend(async ({ createPage }) => {
    const { page, errors } = await createPage();
    let chooserCount = 0;
    // Keep interception enabled even between individual file chooser waits.
    page.on("filechooser", () => { chooserCount += 1; });
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator("#inbox-history").getByText("Входящее 202").waitFor();
    const text = page.locator("#inbox-text");
    const attach = page.locator(".inbox-attach-button");
    const focusIndicator = () => attach.evaluate((label) => {
      const { outlineStyle, outlineWidth } = getComputedStyle(label);
      return outlineStyle !== "none" && parseFloat(outlineWidth) > 0;
    });
    const composer = page.locator("#inbox-composer");

    for (const theme of ["light", "dark"]) {
      await page.evaluate((theme) => {
        window.Telegram.WebApp.colorScheme = theme;
        for (const callback of window.Telegram.WebApp.__callbacks.themeChanged || []) callback();
      }, theme);
      assert.equal(await page.locator(":root").getAttribute("data-theme"), theme);
      await text.focus();
      assert.equal(await focusIndicator(), false);
      const composerBox = await composer.boundingBox();
      const attachBox = await attach.boundingBox();
      await page.keyboard.press("Shift+Tab");
      assert.equal(await page.locator(":focus").getAttribute("id"), "inbox-file");
      assert.equal(await focusIndicator(), true, `Visible outline in ${theme} theme`);
      assert.deepEqual(await composer.boundingBox(), composerBox);
      assert.deepEqual(await attach.boundingBox(), attachBox);
      await mkdir(screenshots, { recursive: true });
      await page.screenshot({ path: resolve(screenshots, `inbox-attachment-focus-${theme}.png`) });

      assert.equal(await page.locator(":focus").getAttribute("id"), "inbox-file");
      const beforeKeyboard = chooserCount;
      const keyboardChooserPromise = page.waitForEvent("filechooser");
      await page.keyboard.press("Enter");
      const keyboardChooser = await keyboardChooserPromise;
      assert.equal(await keyboardChooser.element().getAttribute("id"), "inbox-file");
      await keyboardChooser.setFiles([]);
      await page.keyboard.press("Tab");
      assert.equal(await page.locator(":focus").getAttribute("id"), "inbox-text");
      assert.equal(await focusIndicator(), false);
      assert.equal(chooserCount, beforeKeyboard + 1);

      const [mouseChooser] = await Promise.all([page.waitForEvent("filechooser"), attach.click()]);
      assert.equal(await mouseChooser.element().getAttribute("id"), "inbox-file");
      await mouseChooser.setFiles([]);
      assert.equal(chooserCount, beforeKeyboard + 2);
    }
    assert.deepEqual(errors, []);
  });
});

test("A legacy document above 20 MB keeps its name and loses the download action", async () => {
  await withBackend(async ({ db, createPage }) => {
    for (const [id, size] of [[203, 20_000_000], [204, 20_000_001]]) {
      db.messages.push({
        ...incoming(id),
        kind: "document",
        text: null,
        attachment: { kind: "document", filename: id + ".pdf", size, available: true },
      });
    }
    const { page, errors } = await createPage(123, 320);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-download="203"]').waitFor();
    await page.locator('[data-inbox-message="204"] .inbox-media-unavailable')
      .getByText(/204\.pdf.*20\s000\s001 Б.*Недоступно по размеру/).waitFor();
    assert.equal(await page.locator('[data-inbox-download="204"]').count(), 0);
    assert.deepEqual(errors, []);
  });
});

test("Multipart upload preserves caption, file and key across 202 loss, rejects 413/415", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.legacyHistory = true;
    const { page, errors } = await createPage(123, 390);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-reply="201"]').click();
    db.failUpload = true;
    await page.locator("#inbox-file").setInputFiles({
      name: "report.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.7\nTest report\n"),
    });
    await page.locator("#inbox-text").fill("Подпись к PDF");
    await page.locator("#inbox-send").click();
    await page.locator("#inbox-history").getByText("Результат неизвестен").waitFor();
    assert.equal(await page.locator("#inbox-file-preview").isVisible(), true);
    assert.equal(await page.locator("#inbox-text").inputValue(), "Подпись к PDF");
    assert.equal(db.uploadByKey.size, 1);
    const [key, stored] = [...db.uploadByKey.entries()][0];
    assert.equal(stored.kind, "document");
    assert.equal(stored.caption, "Подпись к PDF");
    assert.equal(stored.reply, "201");
    assert.equal(stored.filename, "report.pdf");
    assert.ok(stored.raw.includes("%PDF-1.7"));
    assert.ok(db.requests.find((r) => r.path.endsWith("/attachments")).contentType.includes("boundary="));

    await page.locator("#inbox-send").click();
    assert.equal(db.requests.filter((r) => r.method === "POST" && r.path.endsWith("/attachments")).length, 1);
    await page.locator("#inbox-history").getByRole("button", { name: "Сверить и повторить" }).click();
    await page.locator("#inbox-file-preview").waitFor({ state: "hidden" });
    const attempts = db.requests.filter((r) => r.method === "POST" &&
      r.path === "/api/admin/conversations/11/attachments");
    assert.equal(attempts.length, 2);
    assert.equal(attempts[0].key, attempts[1].key);
    assert.equal(attempts[0].key, key);
    assert.equal(db.uploadByKey.size, 1);
    assert.equal(db.messages.filter((message) => message.caption === "Подпись к PDF").length, 1);

    const postsBeforeOversizePhoto = db.requests.filter((request) =>
      request.method === "POST" && request.path.endsWith("/attachments")).length;
    await page.locator("#inbox-file").setInputFiles({
      name: "large-photo.jpg", mimeType: "image/jpeg",
      buffer: Buffer.alloc(11 * 1024 * 1024),
    });
    await page.locator("#inbox-file-status").getByText(/10 МиБ/).waitFor();
    await page.locator("#inbox-send").click();
    assert.equal(db.requests.filter((request) =>
      request.method === "POST" && request.path.endsWith("/attachments")).length,
    postsBeforeOversizePhoto, "Photo >10 MiB must be rejected before multipart upload");
    assert.equal(await page.locator("#inbox-file-preview").isVisible(), true);

    await page.locator("#inbox-file").setInputFiles({
      name: "image.jpg", mimeType: "image/jpeg", buffer: Buffer.from([0xff, 0xd8, 0xff, 0xd9]),
    });
    db.uploadFault = 415;
    await page.locator("#inbox-text").fill("Неправильная фотография");
    await page.locator("#inbox-send").click();
    await page.locator("#inbox-compose-status").getByText("Формат файла не поддерживается.", { exact: false }).waitFor();
    assert.equal(await page.locator("#inbox-file-preview").isVisible(), true);
    assert.equal(await page.locator("#inbox-text").inputValue(), "Неправильная фотография");
    db.uploadFault = null;
    await page.locator("#inbox-file").setInputFiles({
      name: "other-image.jpg", mimeType: "image/jpeg", buffer: Buffer.from([0xff, 0xd8, 0xff, 0xd9]),
    });
    await page.locator("#inbox-send").click();
    await page.locator("#inbox-file-preview").waitFor({ state: "hidden" });
    const photo = [...db.uploadByKey.values()].find((entry) => entry.kind === "photo");
    assert.ok(photo && photo.caption === "Неправильная фотография");

    await page.locator("#inbox-file").setInputFiles({
      name: "voice.ogg", mimeType: "audio/ogg", buffer: Buffer.from("OggS..OpusHead"),
    });
    db.uploadFault = 413;
    await page.locator("#inbox-send").click();
    await page.locator("#inbox-compose-status").getByText("Файл слишком большой.", { exact: false }).waitFor();
    assert.equal(await page.locator("#inbox-file-preview").isVisible(), true);
    db.uploadFault = null;
    await page.locator("#inbox-file").setInputFiles({
      name: "other-voice.ogg", mimeType: "audio/ogg", buffer: Buffer.from("OggS..OpusHead"),
    });
    await page.locator("#inbox-send").click();
    await page.locator("#inbox-file-preview").waitFor({ state: "hidden" });
    assert.ok([...db.uploadByKey.values()].some((entry) => entry.kind === "voice"));

    await page.locator("#inbox-file").setInputFiles({
      name: "oversize.pdf", mimeType: "application/pdf",
      buffer: Buffer.alloc(20_000_001),
    });
    await page.locator("#inbox-send").click();
    await page.locator("#inbox-file-status").getByText(/превышает 20 МБ/).waitFor();
    assert.equal(db.uploadByKey.size, 3);
    await page.locator("#inbox-remove-file").click();
    assert.equal(await page.locator("#inbox-file-preview").isVisible(), false);
    await mkdir(screenshots, { recursive: true });
    await page.screenshot({ path: resolve(screenshots, "inbox-media-upload-mobile.png") });
    assert.deepEqual(errors, []);
  });
});


const campaignDialog = (page) => page.locator("#confirm-dialog");
const campaignConfirm = (page) => campaignDialog(page).locator("#dialog-confirm");
const cancelCampaign = (page) => campaignDialog(page).getByRole("button", { name: "Отмена" });
const chooseManual = (page) => page.getByRole("radio", { name: "Выбрать вручную" }).check();

async function openCampaignGroups(page) {
  const groups = page.locator("#campaign-groups");
  if (await groups.getAttribute("open") === null) await groups.locator("summary").click();
}

test("Campaign preview uses the server union, invalidates on selection changes and preserves payouts", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.users.push({ id: 4, full_name: "Ольга Сидорова", study_group: { id: 10, code: "Г-10" } });
    const { page, errors } = await createPage(123, 390);
    await page.evaluate(async () => {
      const { state } = await import("/miniapp/js/store.js");
      state.selectedPayoutId = 71;
      state.selectedUsers = new Set([1, 3]);
      state.selectedUsersByPayout.set(71, new Set([1, 3]));
    });
    await page.locator("#inbox-open").click();
    const posts = () => db.requests.filter((entry) =>
      entry.method === "POST" && entry.path.startsWith("/api/admin/message-campaigns"));
    await page.getByRole("button", { name: "Создать рассылку" }).click();
    assert.equal(await campaignConfirm(page).isVisible(), false);
    await chooseManual(page);
    await openCampaignGroups(page);
    await page.locator('[data-campaign-user="1"]').check();
    await page.locator('[data-campaign-group="9"]').check();
    await page.locator("#campaign-user-search").fill("Иван");
    await page.locator('[data-campaign-user="2"]').waitFor();
    await page.locator("#campaign-user-search").press("Enter");
    await page.locator("#campaign-user-filter").selectOption("10");
    await page.locator("#campaign-users").getByText("Пользователи не найдены.").waitFor();
    assert.equal(await page.locator('[data-campaign-group="10"]').isChecked(), false);
    assert.equal(await page.locator("#campaign-hidden-users").innerText(), "Анна Петрова");
    assert.deepEqual(posts(), []);
    await page.locator("#campaign-user-filter").selectOption("");
    await page.locator('[data-campaign-user="2"]').check();
    await page.locator("#campaign-text").fill("Расписание встреч обновлено");
    await page.locator("#campaign-preview-button").press("Enter");
    await campaignDialog(page).waitFor({ state: "visible" });
    await page.locator("#campaign-preview-count").getByText("2 получателя").waitFor();
    assert.equal(await cancelCampaign(page).evaluate((node) => node === document.activeElement), true);
    await campaignDialog(page).getByText("Состав рассылки").click();
    await page.locator(".campaign-preview-user").first().waitFor();
    assert.equal(await page.locator(".campaign-preview-user").count(), 2);
    assert.match(await page.locator("#campaign-preview-users").innerText(), /Иван Иванов/);
    assert.match(await page.locator("#campaign-preview-users").innerText(), /Анна Петрова/);

    assert.equal(await page.locator("#campaign-preview-button").isVisible(), true);
    assert.equal(posts().length, 1);
    assert.equal(posts()[0].path, "/api/admin/message-campaigns/preview");
    assert.equal(posts().length, 1);
    await page.keyboard.press("Escape");
    await campaignDialog(page).waitFor({ state: "hidden" });
    assert.equal(await page.locator("#campaign-preview-button").evaluate((node) => node === document.activeElement), true);
    assert.equal(await page.locator("#campaign-editor").isVisible(), true);
    assert.equal(await page.locator("#campaign-user-search").inputValue(), "Иван");
    assert.equal(await page.locator("#campaign-hidden-users").innerText(), "Анна Петрова");
    assert.equal(await page.locator("#campaign-text").inputValue(), "Расписание встреч обновлено");
    await page.locator('[data-campaign-group="10"]').check();
    assert.equal(await campaignDialog(page).isVisible(), false,
      "Criteria changes after preview require a new server preview");
    await page.locator("#campaign-preview-button").click();
    await campaignDialog(page).waitFor({ state: "visible" });
    await page.locator("#campaign-preview-count").getByText("3 получателя").waitFor();
    await campaignDialog(page).getByText("Состав рассылки").click();
    await page.locator(".campaign-preview-user").first().waitFor();
    assert.match(await page.locator("#campaign-preview-users").innerText(), /Ольга Сидорова/);
    await page.evaluate(() => window.Telegram.WebApp.BackButton.click());
    await page.locator("#campaign-text").fill("Расписание встреч уточнено");
    assert.equal(await campaignConfirm(page).isVisible(), false);
    await page.locator("#campaign-preview-button").click();
    await page.locator("#campaign-preview-count").getByText("3 получателя").waitFor();
    await page.locator("#campaign-preview-text").getByText("Расписание встреч уточнено").waitFor();
    const reached = new Promise((done) => { db.createWaitReached = done; });
    db.createWait = true;
    await page.evaluate(() => {
      const button = document.getElementById("dialog-confirm");
      button.click();
      button.click();
    });
    await reached;
    assert.equal(await campaignConfirm(page).isDisabled(), true);
    assert.equal(await page.locator('[data-campaign-group="9"]').isDisabled(), true,
      "Cannot change a campaign's source criteria while confirmation is in flight");
    assert.equal(await page.locator("#campaign-text").isDisabled(), true);
    assert.equal(db.requests.filter((entry) =>
      entry.method === "POST" && entry.path === "/api/admin/message-campaigns").length, 1,
      "Concurrent confirmation must create only one request");
    db.releaseCreate?.();
    await page.locator("#inbox-campaign-history-screen").waitFor({ state: "visible" });
    await page.locator('[data-campaign-id="1"]').waitFor();
    assert.equal(db.campaigns.length, 1);
    assert.equal(db.campaigns[0].recipients.length, 3);
    assert.deepEqual(db.campaigns[0].recipients.map((r) => r.user_id), [1, 2, 4]);
    const post = db.campaignKeys.values().next().value;
    assert.deepEqual(post.payload, {
      user_ids: [1, 2], study_group_ids: [9, 10], text: "Расписание встреч уточнено",
      recipient_set_sha256: createHash("sha256").update("[1,2,4]").digest("hex"),
    });
    assert.deepEqual(await page.evaluate(async () => {
      const { state } = await import("/miniapp/js/store.js");
      return [state.selectedPayoutId, [...state.selectedUsers],
        [...state.selectedUsersByPayout.get(71)]];
    }), [71, [1, 3], [1, 3]]);

    const item = db.campaigns[0];
    item.recipients[0].status = "sent";
    item.recipients[1].status = "failed";
    item.recipients[1].error_code = "bot_blocked";
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await page.locator('[data-campaign-id="1"]').getByText(/Ошибок · 1/).waitFor();
    await page.locator('[data-campaign-id="1"]').click();
    await page.locator("#campaign-detail-recipients").getByText("bot_blocked").waitFor();
    assert.equal(await page.locator("#campaign-retry-button").isVisible(), true);
    await page.locator("#campaign-retry-button").click();
    await page.waitForFunction(() => document.querySelector("#campaign-detail-recipients")?.textContent
      .includes("Повторов: 1"));
    assert.equal(item.recipients[0].status, "sent");
    assert.equal(item.recipients[0].retry_count, 0);
    assert.equal(item.recipients[1].status, "queued");
    assert.equal(item.recipients[1].retry_count, 1);
    assert.equal(await page.locator("#campaign-retry-button").isVisible(), false);
    assert.equal(await page.locator("[data-mobile-view]").count(), 4);
    assert.equal(await page.locator("[data-inbox-write]").count(), 0);
    assert.deepEqual(errors, []);
  });
});

test("Campaign network loss reuses idempotency key; error and revocation preserve or close state", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page, errors } = await createPage(555, 390);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-campaign-new").click();
    await chooseManual(page);
    await openCampaignGroups(page);
    await page.locator('[data-campaign-group="9"]').check();
    await page.locator("#campaign-text").fill("Важная информация");
    db.previewFailure = true;
    await page.locator("#campaign-preview-button").click();
    await page.locator("#campaign-compose-error").getByText(/Приложение временно недоступно/).waitFor();
    assert.equal(await page.locator('[data-campaign-group="9"]').isChecked(), true);
    db.previewFailure = false;
    await page.locator("#campaign-preview-button").click();
    await campaignDialog(page).waitFor({ state: "visible" });

    db.createFailureAfterCommit = true;
    await campaignConfirm(page).click();
    await page.locator("#campaign-compose-error").getByText(/Результат действия неизвестен.*Проверьте рассылку в истории/).waitFor();
    await campaignDialog(page).waitFor({ state: "hidden" });
    assert.equal(await page.locator('[data-campaign-group="9"]').isChecked(), true);
    db.users[2].study_group = { id: 9, code: "Г-9" };
    await page.getByRole("button", { name: "Повторить отправку" }).click();
    await campaignConfirm(page).click();
    await page.locator("#inbox-campaign-history-screen").waitFor({ state: "visible" });
    const posts = db.requests.filter((request) => request.method === "POST" &&
      request.path === "/api/admin/message-campaigns");
    assert.equal(posts.length, 2);
    assert.ok(posts[0].key && posts[0].key === posts[1].key);
    assert.equal(posts[0].body, posts[1].body);
    assert.equal(db.campaigns.length, 1);
    assert.deepEqual(db.campaigns[0].recipients.map((r) => r.user_id), [1]);

    await page.locator("#inbox-back").click();
    await page.locator("#inbox-campaign-new").click();
    await chooseManual(page);
    await openCampaignGroups(page);
    await page.locator('[data-campaign-group="9"]').check();
    await page.locator("#campaign-text").fill("Проверка прав доступа");
    await page.locator("#campaign-preview-button").click();
    await campaignDialog(page).waitFor({ state: "visible" });
    db.granted.delete(555);
    await campaignConfirm(page).click();
    await page.locator("#inbox-dialog").waitFor({ state: "hidden" });
    assert.equal(await page.locator("#inbox-open").isVisible(), false);
    assert.deepEqual(errors, []);
  });
});

test("Campaign composition, preview and history have mobile and desktop screenshots", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.users.push({ id: 4, full_name: "Ольга Сидорова", study_group: { id: 10, code: "Г-10" } });
    const { page, errors } = await createPage(123, 390);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-campaign-new").click();
    await chooseManual(page);
    await openCampaignGroups(page);
    await page.locator('[data-campaign-group="9"]').check();
    await page.locator('[data-campaign-group="10"]').check();
    await page.locator("#campaign-user-search").fill("Иван");
    await page.locator('[data-campaign-user="2"]').check();
    await page.locator("#campaign-text").fill("Добрый день!\nНачинаем мероприятие в 12:00.");
    await mkdir(screenshots, { recursive: true });
    for (const theme of ["light", "dark"]) {
      await page.evaluate((value) => {
        window.Telegram.WebApp.colorScheme = value;
        for (const callback of window.Telegram.WebApp.__callbacks.themeChanged || []) callback();
      }, theme);
      for (const width of [320, 390, 768, 1280]) {
        await page.setViewportSize({ width, height: 844 });
        await page.evaluate(() => {
          window.Telegram.WebApp.viewportHeight = 844;
          for (const callback of window.Telegram.WebApp.__callbacks.viewportChanged || []) callback();
        });
        assert.equal(await page.evaluate(() =>
          document.documentElement.scrollWidth <= window.innerWidth + 1), true);
        assert.equal(await campaignConfirm(page).isVisible(), false);
        await page.screenshot({ path: resolve(screenshots,
          "campaign-selection-" + theme + "-" + width + ".png") });
        await page.locator("#campaign-preview-button").click();
        await page.locator("#campaign-preview-count").getByText("3 получателя").waitFor();
        await page.screenshot({ path: resolve(screenshots,
          "campaign-preview-" + theme + "-" + width + ".png") });
        await cancelCampaign(page).click();
        await page.evaluate(() => {
          document.querySelector("#inbox-campaign-compose-screen .campaign-content").scrollTop = 0;
        });
      }
    }
    await page.locator("#campaign-preview-button").click();
    await campaignConfirm(page).click();
    await page.locator("#inbox-campaign-history-screen").waitFor({ state: "visible" });
    await page.locator('[data-campaign-id="1"]').click();
    await page.locator("#campaign-detail-recipients .campaign-recipient").first().waitFor();
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: resolve(screenshots, "campaign-history-mobile.png") });
    await page.setViewportSize({ width: 1280, height: 844 });
    await page.screenshot({ path: resolve(screenshots, "campaign-history-desktop.png") });
    await page.locator("#inbox-back").click();
    assert.equal(await page.locator("#inbox-list-screen").isVisible(), true);
    await page.locator("#inbox-new").click();
    assert.equal(await page.locator("#inbox-new-screen").isVisible(), true);
    assert.equal(await page.locator("[data-mobile-view]").count(), 4);
    assert.deepEqual(errors, []);
  });
});



for (const [browserName, engine] of [["Chromium", chromium], ["WebKit", webkit]]) {
  test("Campaign all scope and inline history work in " + browserName, async () => {
    await withBackend(async ({ db, createPage }) => {
      for (let id = 4; id <= 55; id++) {
        db.users.push({ id, full_name: "Пользователь " + id, study_group: null, registered: id < 55 });
      }
      db.nextCampaignId = 54;
      db.groups.push(...Array.from({ length: 10 }, (_, index) =>
        ({ id: index + 11, code: "Группа " + (index + 11) })));
      const { page, errors } = await createPage(123, 390);
      await page.locator("#inbox-open").click();
      await page.locator("#inbox-campaign-new").click();
      const button = page.getByRole("button", { name: "Разослать" });
      assert.equal(await button.isDisabled(), true);
      assert.equal(db.requests.some((request) => request.path === "/api/admin/users" &&
        request.query.includes("registered_only=true")), false);
      await page.locator("#campaign-text").fill("Сообщение для всех");
      const all = page.getByRole("radio", { name: /Все зарегистрированные/ });
      await all.check();
      await page.getByRole("button", { name: "Снять выбор" }).click();
      assert.equal(await all.isChecked(), false);
      assert.equal(await button.isDisabled(), true);
      await chooseManual(page);
      await page.locator('[data-campaign-user="1"]').waitFor();
      assert.equal(await page.locator("#campaign-groups").getAttribute("open"), null);
      await openCampaignGroups(page);
      for (const theme of ["light", "dark", "custom"]) {
        await page.evaluate((theme) => {
          const webApp = window.Telegram.WebApp;
          webApp.colorScheme = theme === "dark" ? "dark" : "light";
          webApp.themeParams = theme === "custom" ? {
            bg_color: "#f4f6f8", secondary_bg_color: "#f4f6f8",
            button_color: "#f4f6f8", button_text_color: "#f4f6f8",
          } : {};
          for (const callback of webApp.__callbacks.themeChanged || []) callback();
        }, theme);
        for (const width of [320, 390, 768, 1280]) {
          await page.setViewportSize({ width, height: 844 });
          const groups = await page.locator(".campaign-group-options .campaign-group")
            .evaluateAll((nodes) => nodes.map((node) => {
              const { width, left } = node.getBoundingClientRect();
              return [Math.round(width), Math.round(left)];
            }));
          assert.equal(new Set(groups.map(([w]) => w)).size, 1, "Group columns have equal widths");
          const search = await page.locator("#campaign-user-search").boundingBox();
          const group = await page.locator("#campaign-user-filter").boundingBox();
          assert.deepEqual([search.height, group.height], [44, 44], browserName + " " + theme + " " + width);
          const action = await button.boundingBox();
          assert.ok(action.y >= 0 && action.y + action.height <= 844);
          assert.equal(await page.locator(".campaign-content").first().evaluate(
            (node) => node.scrollWidth <= node.clientWidth,
          ), true);
        }
      }
      await page.setViewportSize({ width: 390, height: 844 });
      await all.check();
      let releasePreview;
      await page.route("**/api/admin/message-campaigns/preview", async (route) => {
        await new Promise((resolve) => { releasePreview = resolve; });
        await route.fallback();
      }, { times: 1 });
      const previewRequested = page.waitForRequest((request) =>
        request.url().endsWith("/api/admin/message-campaigns/preview"));
      await button.click();
      await previewRequested;
      await campaignDialog(page).getByText("Уточняем состав получателей…").waitFor();
      assert.equal(await campaignConfirm(page).isDisabled(), true);
      releasePreview();
      await page.getByText("Всем зарегистрированным · 54 получателя").waitFor();
      assert.equal(await page.locator("#campaign-preview-users").isVisible(), false);
      await campaignDialog(page).getByText("Состав рассылки").click();
      await page.locator("#campaign-preview-users").getByText("Пользователь 54", { exact: true }).waitFor();
      assert.equal(await page.locator("#campaign-preview-users").getByText("Пользователь 55").count(), 0);
      assert.equal((await campaignConfirm(page).innerText()), "Отправить 54 получателям");
      const border = await campaignConfirm(page).evaluate((node) => {
        const { backgroundColor, borderTopColor } = getComputedStyle(node);
        return [backgroundColor, borderTopColor];
      });
      assert.deepEqual(border, ["rgb(244, 246, 248)", "rgb(0, 0, 0)"]);
      assert.equal(db.requests.filter((request) =>
        request.method === "POST" && request.path === "/api/admin/message-campaigns",
      ).length, 0);
      await campaignConfirm(page).click();
      await page.locator('[data-campaign-id="54"]').waitFor();
      for (const post of db.requests.filter((request) =>
        request.method === "POST" && request.path.startsWith("/api/admin/message-campaigns"),
      )) assert.equal(JSON.parse(post.body).scope, "all_registered");
      const campaign = db.campaigns[0];
      assert.equal(campaign.recipients.length, 54);
      assert.equal(campaign.recipients.at(-1).user_id, 54);
      assert.equal(campaign.recipients.at(-1).study_group_name, null);

      const longText = "Длинное объявление\n" + "Обновление расписания. ".repeat(20);
      db.campaigns = Array.from({ length: 53 }, (_, index) => {
        const id = 53 - index;
        const count = ({ 53: 1, 52: 2, 51: 5, 2: 21 })[id] || 1;
        return { ...campaign, id, text: id === 2 ? longText : "Объявление " + id,
          recipients: campaign.recipients.slice(0, count).map((recipient) =>
            ({ ...recipient, status: "sent" })) };
      });
      const reopenHistory = async () => {
        await page.locator("#inbox-back").click();
        await page.locator("#inbox-campaign-history").click();
      };
      await reopenHistory();
      for (const [id, count] of [[53, 1], [52, 2], [51, 5]]) {
        const row = page.locator('[data-campaign-id="' + id + '"]');
        await row.getByText("Отправлено " + count + " из " + count).waitFor();
        assert.equal(await row.getAttribute("aria-expanded"), "false");
      }
      await page.locator("#campaign-history-more").click();
      const older = page.locator('[data-campaign-id="2"]');
      await older.click();
      await page.locator("#campaign-detail-text").getByText(/Длинное объявление/).waitFor();
      assert.equal(await page.locator("#campaign-detail-text").textContent(), longText);
      assert.equal(await page.locator('[data-history-id="2"] #campaign-detail').count(), 1);
      await older.getByText("Отправлено 21 из 21").waitFor();
      await older.focus();
      const scroll = page.locator("#inbox-campaign-history-screen .campaign-content");
      const previous = await scroll.evaluate((node) => node.scrollTop);
      assert.ok(previous > 1000);
      const anchorBefore = (await older.boundingBox()).y;

      db.campaignHistoryFailure = true;
      await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
      await page.locator("#campaign-history-refresh").waitFor();
      assert.equal(await older.getAttribute("aria-expanded"), "true");
      assert.equal(await older.evaluate((node) => node === document.activeElement), true);
      assert.ok(Math.abs((await older.boundingBox()).y - anchorBefore) <= 1);
      db.campaignHistoryFailure = false;
      db.campaigns.find((row) => row.id === 2).recipients[0].status = "failed";
      await page.locator("#campaign-history-refresh").click();
      await older.getByText(/Отправлено 20 из 21.*Ошибок · 1/).waitFor();
      await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
      await page.locator("#campaign-retry-button").waitFor();
      assert.equal(await page.locator('[data-history-id="2"] #campaign-detail').count(), 1);
      assert.equal(await page.locator("#campaign-detail-recipients .campaign-recipient").count(), 21);
      assert.deepEqual(errors, []);
    }, { engine });
  });
}

test("Campaign retry asks for fresh review when another delivery becomes uncertain", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.campaigns.push({
      id: 1, text: "Расписание", actor: 123, created_at: "2026-11-16T12:31:00Z",
      recipients: [
        { user_id: 1, full_name: "Анна Петрова", status: "failed", retry_count: 0 },
        { user_id: 2, full_name: "Иван Иванов", status: "sent", retry_count: 0 },
      ],
    });
    const [first, second] = db.campaigns[0].recipients;
    const { page, errors } = await createPage();
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-campaign-history").click();
    await page.locator('[data-campaign-id="1"]').click();
    const retry = page.getByRole("button", { name: "Повторить неуспешные" });
    await retry.waitFor();
    assert.equal(await page.locator("#campaign-retry-warning").isVisible(), false);
    second.status = "failed";
    second.delivery_outcome_uncertain = true;
    await retry.click();
    await page.getByText("Состав неуспешных доставок изменился.", { exact: false }).waitFor();
    assert.deepEqual([first.status, second.status], ["failed", "failed"]);
    await page.locator("#campaign-retry-warning").waitFor();
    await retry.click();
    await page.locator('[data-campaign-id="1"]').getByText(/В работе · 2/).waitFor();
    assert.deepEqual([first.retry_count, second.retry_count], [1, 1]);
    assert.deepEqual(errors, []);
  });
});

test("Late retry of campaign A must not override selected campaign B or expose stale retry", async () => {
  await withBackend(async ({ db, createPage }) => {
    const recipient = (user_id, full_name, status) => ({
      user_id, full_name, study_group_name: null,
      status, error_code: status === "failed" ? "bot_blocked" : null,
      retry_count: 0, conversation_id: 10 + user_id, message_id: 1000 + user_id,
    });
    db.campaigns.push(
      { id: 2, text: "Сообщение B", actor: 123, created_at: "2026-11-16T12:32:00Z",
        recipients: [recipient(2, "Иван Иванов", "sent")] },
      { id: 1, text: "Сообщение A", actor: 123, created_at: "2026-11-16T12:31:00Z",
        recipients: [recipient(1, "Анна Петрова", "failed")] },
    );
    db.nextCampaignId = 3;
    const { page, errors } = await createPage(123, 390);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-campaign-history").click();
    await page.locator('[data-campaign-id="1"]').click();
    await page.locator("#campaign-detail-recipients").getByText("Анна Петрова").waitFor();
    assert.equal(await page.locator("#campaign-retry-button").isVisible(), true);

    db.retryWaitCampaignId = 1;
    const retryRequest = page.waitForRequest((request) =>
      request.method() === "POST" &&
      request.url().endsWith("/api/admin/message-campaigns/1/retry-failed"));
    await page.locator("#campaign-retry-button").click();
    await retryRequest;

    db.detailFailureIds.add(2);
    await page.locator('[data-campaign-id="2"]').click();
    await page.locator("#campaign-detail-status").getByText(/Приложение временно недоступно/).waitFor();
    assert.equal(await page.locator("#campaign-detail-id").innerText(), "#2");
    assert.equal(await page.locator("#campaign-detail-recipients").innerText(), "",
      "A's details must be cleared immediately when B is selected");
    assert.equal(await page.locator("#campaign-retry-button").isVisible(), false,
      "A's retry button must never apply to selected B after B load fails");

    db.detailFailureIds.delete(2);
    await page.locator("#campaign-detail-refresh").click();
    await page.locator("#campaign-detail-recipients").getByText("Иван Иванов").waitFor();
    assert.equal(await page.locator("#campaign-detail-id").innerText(), "#2");
    assert.equal(await page.locator("#campaign-retry-button").isVisible(), false);

    assert.equal(typeof db.releaseRetry, "function", "Retry A is still in flight");
    const retryResponse = page.waitForResponse((response) =>
      response.request().method() === "POST" &&
      response.url().endsWith("/api/admin/message-campaigns/1/retry-failed"));
    db.releaseRetry();
    await retryResponse;
    await page.locator('[data-campaign-id="1"]').getByText(/В работе · 1/).waitFor();
    assert.equal(await page.locator("#campaign-detail-id").innerText(), "#2",
      "Late retry A must not switch away from B");
    assert.match(await page.locator("#campaign-detail-recipients").innerText(), /Иван Иванов/);
    assert.doesNotMatch(await page.locator("#campaign-detail-recipients").innerText(), /Анна Петрова/);
    assert.equal(await page.locator("#campaign-retry-button").isVisible(), false);
    assert.equal(db.campaigns[0].recipients[0].status, "sent");
    assert.equal(db.campaigns[0].recipients[0].retry_count, 0);
    assert.equal(db.campaigns[1].recipients[0].status, "queued");
    assert.equal(db.campaigns[1].recipients[0].retry_count, 1);
    assert.deepEqual(errors, []);
  });
});



test("An empty draft and an empty resolved group cannot send a campaign", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page, errors } = await createPage(123, 320);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-campaign-new").click();
    await page.locator("#campaign-text").fill("Группа без участников");
    assert.equal(await page.locator("#campaign-preview-button").isDisabled(), true);
    await chooseManual(page);
    await openCampaignGroups(page);
    assert.equal(db.requests.some((request) => request.path.includes("/message-campaigns")), false);

    await page.locator('[data-campaign-group="10"]').check();
    await page.locator("#campaign-preview-button").click();
    await page.locator("#campaign-preview-count").getByText("По выбранным критериям нет зарегистрированных получателей.").waitFor();
    assert.equal(await campaignConfirm(page).isDisabled(), true);
    await cancelCampaign(page).click();
    await page.locator("#inbox-back").click();
    await page.locator("#inbox-campaign-new").click();
    assert.equal(await campaignDialog(page).isVisible(), false);
    assert.equal(await page.locator('[data-campaign-group="10"]').isChecked(), true);
    assert.equal(await page.locator("#campaign-text").inputValue(), "Группа без участников");
    assert.equal(db.campaigns.length, 0);
    assert.deepEqual(errors, []);
  });
});

test("Changed campaign recipients require a new explicit confirmation", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page, errors } = await createPage(123, 390);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-campaign-new").click();
    await chooseManual(page);
    await openCampaignGroups(page);
    await page.locator('[data-campaign-group="9"]').check();
    await page.locator("#campaign-text").fill("Confirmed text");
    await page.locator("#campaign-preview-button").click();
    await campaignDialog(page).getByText("Анна Петрова · Г-9").waitFor();
    db.users[0].study_group = null;
    db.users[1].study_group = { id: 9, code: "Г-9" };
    await campaignConfirm(page).click();
    await campaignDialog(page).getByText("Иван Иванов · Г-9").waitFor();
    await campaignDialog(page).getByText(/Состав получателей изменился.*Добавлены · Иван Иванов.*Исключены · Анна Петрова/).waitFor();
    assert.equal(await page.locator("#campaign-text").inputValue(), "Confirmed text");
    assert.equal(await page.locator('[data-campaign-group="9"]').isChecked(), true);
    assert.equal(db.campaigns.length, 0);
    const posts = () => db.requests.filter((r) =>
      r.method === "POST" && r.path === "/api/admin/message-campaigns");
    assert.equal(posts().length, 1);
    await campaignConfirm(page).click();
    await page.locator("#inbox-campaign-history-screen").waitFor({ state: "visible" });
    assert.equal(posts().length, 2);
    assert.notEqual(posts()[0].key, posts()[1].key);
    assert.deepEqual(db.campaigns[0].recipients.map((r) => r.user_id), [2]);
    assert.deepEqual(errors, []);
  });
});



test("A late campaign creation response cannot navigate away from the new inbox screen", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page, errors } = await createPage(123, 390);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-campaign-new").click();
    await chooseManual(page);
    await openCampaignGroups(page);
    await page.locator('[data-campaign-group="9"]').check();
    await page.locator("#campaign-text").fill("Confirmed before navigation");
    await page.locator("#campaign-preview-button").click();
    await campaignDialog(page).waitFor({ state: "visible" });

    db.createWait = true;
    const committed = new Promise((done) => { db.createWaitReached = done; });
    await campaignConfirm(page).click();
    await committed;
    await page.keyboard.press("Escape");
    assert.equal(await campaignDialog(page).isVisible(), true);
    await page.evaluate(() => {
      document.getElementById("inbox-dialog").close();
      document.getElementById("inbox-open").click();
    });
    await page.locator("#inbox-new").click();
    await page.locator("#inbox-new-screen").waitFor({ state: "visible" });

    db.releaseCreate();
    await page.waitForFunction(() => document.getElementById("campaign-text").value === "");
    assert.equal(await page.locator("#inbox-new-screen").isVisible(), true);
    assert.equal(await page.locator("#inbox-campaign-history-screen").isVisible(), false);
    await page.locator("#inbox-back").click();
    await page.locator("#inbox-campaign-new").click();
    assert.equal(await page.locator("#campaign-text").inputValue(), "");
    assert.equal(await page.locator('[data-campaign-group="9"]').isChecked(), false);
    assert.equal(await campaignDialog(page).isVisible(), false);
    assert.equal(db.campaigns.length, 1);
    assert.deepEqual(errors, []);
  });
});

test("Telegram opens documents with an authenticated ticket and retries after a lost gesture", async () => {
  await withBackend(async ({ db, createPage }) => {
    const ticket = "T".repeat(43);
    db.messages.push({
      ...incoming(204), kind: "document", text: null,
      attachment: { kind: "document", filename: "План.pdf", size: 12, available: true },
    });
    const { page, errors } = await createPage();
    const ticketPath = "/api/admin/chat-messages/204/download-ticket";
    const calls = [];
    let response = { status: 200, json: { ticket, expires_in: 60 } };
    let waitForTicket = null;
    await page.route("**" + ticketPath, async (route) => {
      const request = route.request();
      calls.push({
        method: request.method(), identity: request.headers()["x-telegram-init-data"],
        path: request.url().slice(new URL(request.url()).origin.length), body: request.postData(),
      });
      if (waitForTicket) await waitForTicket;
      await route.fulfill(response);
    });
    await page.evaluate(() => {
      window.openedDocuments = [];
      window.activeGesture = true;
      Object.defineProperty(navigator, "userActivation", { value: {
        get isActive() { return window.activeGesture; },
      } });
      Telegram.WebApp.openLink = (url) => window.openedDocuments.push(url);
    });

    await page.locator("#inbox-open").click();
    const enter = () => page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await enter();
    const doc = page.locator('[data-inbox-download="204"]');
    await doc.evaluate((button) => { button.click(); button.click(); });
    await page.getByText("Не открылось? Нажмите ещё раз.").waitFor();
    assert.deepEqual(calls, [{ method: "POST", identity: "admin:123", path: ticketPath, body: null }]);
    assert.deepEqual(await page.evaluate(() => window.openedDocuments), [
      new URL("download.html#" + ticket, page.url()).href,
    ]);
    assert.ok(!(await page.content()).includes(ticket));
    assert.equal(db.requests.some((request) => request.path === "/api/admin/chat-messages/204/attachment"), false);

    await page.locator("#inbox-back").click();
    await enter();
    await page.evaluate(() => {
      const now = performance.now.bind(performance);
      window.documentClockOffset = 0;
      performance.now = () => now() + window.documentClockOffset;
    });
    let releaseInitialTicket;
    waitForTicket = new Promise((resolve) => { releaseInitialTicket = resolve; });
    try {
      await doc.press("Enter");
      await page.getByText("Готовим ссылку…").waitFor();
      db.messages.find((message) => message.id === 204).caption = "Изменение из SSE";
      await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
      await page.locator("#inbox-history").getByText("Изменение из SSE").waitFor();
      assert.equal(await doc.evaluate((el) => el === document.activeElement), true);
      await page.evaluate(() => { window.documentClockOffset += 1100; });
    } finally {
      releaseInitialTicket();
      waitForTicket = null;
    }
    const open = page.getByRole("button", { name: /Открыть в браузере · План.pdf/ });
    await open.waitFor();
    assert.equal(await open.evaluate((el) => el === document.activeElement), true);
    assert.equal(await page.evaluate(() => navigator.userActivation.isActive), true);
    assert.equal(await page.evaluate(() => window.openedDocuments.length), 1);
    assert.ok(!(await page.content()).includes(ticket));
    await open.press("Enter");
    await page.getByText("Не открылось? Нажмите ещё раз.").waitFor();
    assert.equal(await page.evaluate(() => window.openedDocuments.length), 2);
    assert.equal(calls.length, 2);

    await page.locator("#inbox-back").click();
    await enter();
    await page.evaluate(() => { window.activeGesture = false; });
    await doc.click();
    await open.waitFor();
    await page.evaluate(() => {
      const now = Date.now();
      Date.now = () => now + 61_000;
    });
    await open.click();
    await page.getByText("Срок ссылки истёк. Запросите новую ссылку.").waitFor();
    assert.equal(await page.evaluate(() => window.openedDocuments.length), 2);

    response = { status: 503, json: { detail: ticket } };
    await page.getByRole("button", { name: "Повторить" }).click();
    await page.getByText("Не удалось получить ссылку на документ.").waitFor();
    assert.ok(!(await page.content()).includes(ticket));
    response = { status: 200, json: { ticket, expires_in: 60 } };
    let releaseTicket;
    waitForTicket = new Promise((resolve) => { releaseTicket = resolve; });
    const requested = page.waitForRequest("**" + ticketPath);
    await page.getByRole("button", { name: "Повторить" }).click();
    await requested;
    const aborted = page.waitForEvent("requestfailed", (request) => request.url().endsWith(ticketPath));
    await page.locator("#inbox-back").click();
    try {
      assert.match((await aborted).failure().errorText, /ABORTED/);
    } finally {
      releaseTicket();
      waitForTicket = null;
    }
    await enter();
    assert.equal(await open.count(), 0);

    response = { status: 403, json: { detail: "access revoked" } };
    await doc.click();
    await page.locator("#inbox-dialog").waitFor({ state: "hidden" });
    await page.locator("#inbox-open").waitFor({ state: "hidden" });
    assert.equal(await page.evaluate(() => window.openedDocuments.length), 2);
    assert.deepEqual(errors, []);
  });
});

test("Overlapping document requests reserve automatic handoff for the newest click", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.messages.push(...[204, 205].map((id) => ({
      ...incoming(id), kind: "document", text: null,
      attachment: { kind: "document", filename: id + ".pdf", size: 12, available: true },
    })));
    const { page } = await createPage();
    const firstTicket = "A".repeat(43);
    const secondTicket = "B".repeat(43);
    let releaseFirst;
    const firstResponse = new Promise((resolve) => { releaseFirst = resolve; });
    const firstPath = "**/api/admin/chat-messages/204/download-ticket";
    const secondPath = "**/api/admin/chat-messages/205/download-ticket";
    const fulfill = (route, ticket) => route.fulfill({ json: { ticket, expires_in: 60 } });
    await page.route(firstPath, async (route) => {
      await firstResponse;
      await fulfill(route, firstTicket);
    });
    let secondRequests = 0;
    await page.route(secondPath, (route) => {
      secondRequests++;
      return fulfill(route, secondTicket);
    });
    await page.evaluate(() => {
      window.openedDocuments = [];
      performance.now = () => 5000;
      Object.defineProperty(navigator, "userActivation", { value: { isActive: true } });
      Telegram.WebApp.openLink = (url) => window.openedDocuments.push(new URL(url).hash.slice(1));
    });
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    try {
      const firstRequested = page.waitForRequest(firstPath);
      await page.getByRole("button", { name: /204\.pdf/ }).click();
      await firstRequested;
      await page.getByRole("button", { name: /205\.pdf/ }).click();
      await page.getByText("Не открылось? Нажмите ещё раз.").waitFor();
    } finally {
      releaseFirst();
    }
    const firstOpen = page.getByRole("button", { name: /Открыть в браузере · 204\.pdf/ });
    await firstOpen.waitFor();
    assert.deepEqual(await page.evaluate(() => window.openedDocuments), [secondTicket]);
    const documentRequests = [];
    page.on("request", (request) => {
      if (request.url().endsWith("/download-ticket")) documentRequests.push(request.url());
    });
    await firstOpen.press("Enter");
    await page.getByText("Не открылось? Нажмите ещё раз.").waitFor();
    assert.deepEqual(await page.evaluate(() => window.openedDocuments), [secondTicket, firstTicket]);
    assert.deepEqual(documentRequests, []);
    assert.equal(secondRequests, 1);
  });
});

test("External download cleans the fragment and exchanges once, then saves safe names from memory", async () => {
  await withBackend(async ({ browser, createPage }) => {
    const { page: miniApp } = await createPage();
    const ticket = "M".repeat(43);
    const origin = new URL(miniApp.url()).origin;
    const page = await browser.newPage({ viewport: { width: 320, height: 640 } });
    page.setDefaultTimeout(10000);
    await page.context().addCookies([{ url: origin, name: "session", value: "private" }]);
    const requests = [];
    const traffic = [];
    page.on("request", (request) => traffic.push(request.url()));
    const exchange = "/api/admin/document-download";
    const file = Buffer.from("Synthetic document bytes");
    const disposition = (name) => "attachment; filename*=UTF-8''" + encodeURIComponent(name);
    let response = {
      status: 200,
      headers: { "Content-Type": "application/octet-stream", "Content-Disposition": disposition("Отчёт №1.pdf") },
      body: file,
    };
    await page.route("**" + exchange, async (route) => {
      const request = route.request();
      requests.push({ method: request.method(), headers: await request.allHeaders(), url: request.url() });
      assert.equal(await page.evaluate(() => location.hash), "");
      await route.fulfill(response);
    });
    const downloadUrl = origin + "/miniapp/download.html";
    const visit = async () => {
      const saved = page.waitForEvent("download");
      await page.goto(downloadUrl + "#" + ticket);
      return saved;
    };

    const downloaded = await visit();
    assert.equal(downloaded.suggestedFilename(), "Отчёт №1.pdf");
    assert.deepEqual(await readFile(await downloaded.path()), file);
    const save = page.getByRole("button", { name: "Сохранить файл" });
    const manuallySaved = page.waitForEvent("download");
    await save.press("Enter");
    assert.equal((await manuallySaved).suggestedFilename(), "Отчёт №1.pdf");
    assert.equal(requests.length, 1);
    assert.equal(requests[0].method, "POST");
    assert.equal(requests[0].url, origin + exchange);
    assert.equal(requests[0].headers["x-download-ticket"], ticket);
    for (const header of ["cookie", "referer", "x-telegram-init-data"]) {
      assert.equal(requests[0].headers[header], undefined);
    }
    assert.ok(traffic.every((url) => url.startsWith(origin + "/") && !url.includes(ticket)));
    assert.ok(!(await page.content()).includes(ticket));
    assert.deepEqual(await page.evaluate(() => [localStorage.length, sessionStorage.length]), [0, 0]);

    await mkdir(screenshots, { recursive: true });
    for (const colorScheme of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme });
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      await page.screenshot({ path: resolve(screenshots, "document-download-" + colorScheme + ".png") });
    }

    await page.goto("about:blank");
    await page.goBack();
    await page.locator("#download-status").getByText(/Откройте документ снова/).waitFor();
    assert.equal(page.url(), downloadUrl);
    assert.equal(await save.isVisible(), false);
    assert.equal(requests.length, 1);

    await page.goto("about:blank");
    for (const [filename, expected] of [
      ["..\\общий/Документ.docx", "Документ.docx"], ["report.pdf.exe", "report.pdf.exe.bin"],
      [".hidden.pdf", "document.bin"], ["без расширения", "без расширения.bin"],
    ]) {
      response.headers["Content-Disposition"] = disposition(filename);
      await page.goto(downloadUrl + "#" + ticket);
      await page.getByText(expected, { exact: true }).waitFor();
      await page.goto("about:blank");
    }
    response = { status: 403, json: { detail: ticket } };
    await page.goto(downloadUrl + "#" + ticket);
    await page.getByText(/Срок ссылки истёк или она уже использована/).waitFor();
    assert.equal(await save.isVisible(), false);
    assert.ok(!(await page.content()).includes(ticket));
    const afterDenied = requests.length;
    await page.reload();
    await page.getByText(/Ссылка недействительна/).waitFor();
    assert.equal(requests.length, afterDenied);

    await page.goto("about:blank");
    await page.goto(downloadUrl + "#invalid");
    assert.equal(page.url(), downloadUrl);
    assert.equal(requests.length, afterDenied);
    await page.route(origin + "/embed-test", (route) => route.fulfill({
      contentType: "text/html",
      body: '<iframe src="' + downloadUrl + '#' + ticket + '"></iframe>',
    }));
    await page.goto(origin + "/embed-test");
    const frame = page.frameLocator("iframe");
    await frame.getByText(/Ссылка недействительна/).waitFor();
    assert.equal(await frame.locator("body").evaluate(() => location.hash), "");
    assert.equal(requests.length, afterDenied);

    response = { status: 302, headers: { Location: origin + "/must-not-follow" }, body: "" };
    await page.goto(downloadUrl + "#" + ticket);
    await page.getByText(/Не удалось получить документ/).waitFor();
    assert.ok(!traffic.includes(origin + "/must-not-follow"));
    response = { status: 200, contentType: "text/html", body: "<h2>Unexpected HTML</h2>" };
    await page.goto("about:blank");
    await page.goto(downloadUrl + "#" + ticket);
    await page.getByText(/Не удалось получить документ/).waitFor();
    assert.equal(await save.isVisible(), false);
    assert.equal(await page.getByText("Unexpected HTML").count(), 0);
  });
});

test("Permanent size failure leaves no voice retry before or after refreshed metadata", async () => {
  await withBackend(async ({ db, createPage }) => {
    const id = 205;
    const message = {
      ...incoming(id), kind: "voice", text: null,
      attachment: { kind: "voice", filename: "", size: null, duration: 2, available: true },
    };
    db.messages.push(message);
    db.mediaFaults.set(id, 413);
    const { page } = await createPage(123, 320);
    const open = async () => {
      await page.locator("#inbox-open").click();
      await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    };
    await open();
    const voice = page.locator(`[data-inbox-message="${id}"]`);
    await voice.getByRole("button", { name: /Голосовое сообщение/ }).press("Enter");
    await voice.getByText("Файл превышает допустимый размер.").waitFor();
    assert.equal(await voice.locator(".inbox-attachment button").count(), 0);
    assert.equal(await voice.evaluate((message) => message.matches(":focus-visible")), true);

    message.attachment.available = false;
    await page.reload();
    await open();
    await voice.locator(".inbox-media-unavailable").getByText(/Недоступно/).waitFor();
    assert.equal(await voice.locator(".inbox-attachment button").count(), 0);
    assert.equal(db.requests.filter((request) => request.path.endsWith(`/${id}/attachment`)).length, 1);
  });
});

for (const kind of ["voice retry", "photo", "document", "document ticket", "editor"]) {
  test(`Oversize ${kind} preserves focus when media becomes unavailable`, async () => {
    await withBackend(async ({ db, createPage }) => {
      const id = 205;
      const mediaKind = kind.startsWith("document") ? "document" : kind === "photo" ? "photo" : "voice";
      db.messages.push({
        ...incoming(id), kind: mediaKind, text: null,
        attachment: { kind: mediaKind, filename: "synthetic.pdf", size: null, duration: 2, available: true },
      });
      const { page } = await createPage(123, 320);
      let releaseRead;
      const holdRead = new Promise((resolve) => { releaseRead = resolve; });
      const fault = { status: 413, json: { detail: "attachment too large" } };
      if (kind === "document ticket") {
        await page.evaluate(() => { Telegram.WebApp.openLink = () => {}; });
        await page.route(`**/chat-messages/${id}/download-ticket`, (route) => route.fulfill(fault));
      } else if (kind === "editor" || kind === "photo") {
        await page.route(`**/chat-messages/${id}/attachment`, async (route) => {
          await holdRead;
          await route.fulfill(fault);
        });
      } else {
        db.mediaFaults.set(id, kind === "voice retry" ? 502 : 413);
      }
      await page.locator("#inbox-open").click();
      await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
      const article = page.locator(`[data-inbox-message="${id}"]`);
      const editor = page.locator("#inbox-text");
      await article.locator(".inbox-attachment button").press("Enter");
      if (kind === "voice retry") {
        const retry = article.getByRole("button", { name: "Повторить", exact: true });
        await retry.waitFor();
        assert.equal(await retry.evaluate((button) => button === document.activeElement), true);
        db.mediaFaults.set(id, 413);
        await page.keyboard.press("Enter");
      } else if (kind === "editor") {
        await editor.fill("Продолжаю писать");
        releaseRead();
      } else if (kind === "photo") {
        assert.equal(await article.locator(".inbox-attachment button")
          .evaluate((button) => button === document.activeElement), true);
        releaseRead();
      }
      await article.getByText("Файл превышает допустимый размер.").waitFor();
      assert.equal(await article.locator(".inbox-attachment button").count(), 0);
      if (kind === "editor") {
        assert.equal(await editor.evaluate((field) => field === document.activeElement), true);
        assert.equal(await editor.inputValue(), "Продолжаю писать");
      } else {
        assert.equal(await article.evaluate((message) => message.matches(":focus-visible")), true);
        assert.equal(await article.evaluate((message) => getComputedStyle(message).outlineWidth), "2px");
        if (kind === "voice retry") {
          await mkdir(screenshots, { recursive: true });
          await page.screenshot({ path: resolve(screenshots, "voice-keyboard-permanent.png") });
        }
      }
    });
  });
}

test("An oversized document ticket gives a permanent failure without a retry prompt", async () => {
  await withBackend(async ({ browser, createPage }) => {
    const { page: miniApp } = await createPage();
    const page = await browser.newPage();
    await page.route("**/api/admin/document-download", (route) => route.fulfill({
      status: 413, json: { detail: "attachment too large" },
    }));
    await page.goto(new URL("download.html#" + "M".repeat(43), miniApp.url()).href);
    const status = page.locator("#download-status");
    await status.getByText("Документ превышает допустимый размер.").waitFor();
    assert.doesNotMatch(await status.innerText(), /откройте документ снова/i);
    assert.equal(await page.locator("#download-save").isVisible(), false);
  });
});

test("Successful message reconciliation respects a Tab during the retry", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.legacyHistory = true;
    const { page } = await createPage();
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-message="202"]').waitFor();
    db.failSend = true;
    await page.locator("#inbox-text").fill("Синтетическое сообщение с потерянным ответом");
    await page.locator("#inbox-send").press("Enter");
    const retry = page.getByRole("button", { name: "Сверить и повторить" });
    const started = Promise.withResolvers();
    const held = Promise.withResolvers();
    await page.route("**/api/admin/conversations/11/messages", async (route) => {
      started.resolve();
      await held.promise;
      return route.fallback();
    }, { times: 1 });
    try {
      await retry.press("Enter");
      await started.promise;
      await page.keyboard.press("Tab");
      const movedTo = await page.evaluateHandle(() => document.activeElement);
      assert.equal(await movedTo.evaluate((node) => Boolean(node.closest("#inbox-dialog") &&
        !node.closest('[data-inbox-message^="pending-"]'))), true);
      held.resolve();
      await retry.waitFor({ state: "hidden" });
      await page.waitForFunction(() => !document.querySelector('[data-inbox-message^="pending-"]'));
      assert.equal(await movedTo.evaluate((node) => node === document.activeElement), true);
    } finally {
      held.resolve();
    }
  });
});

test("Chat and campaign history show the unknown delivery outcome at supported widths", async () => {
  await withBackend(async ({ db, createPage }) => {
    const outgoing = (id, fields) => ({
      ...incoming(id), direction: "outgoing", author_admin_telegram_id: 123,
      delivery_status: "sent", ...fields,
    });
    const chatRetryWarning = "Сообщение могло дойти. Повтор может создать дубль.";
    const campaignRetryWarning = "Сообщения могли дойти. Повтор может создать дубли.";
    db.messages = [
      outgoing(201, { text: "Обычное сообщение" }),
      outgoing(202, { text: "Расписание отправлено", delivery_outcome_uncertain: true }),
      outgoing(203, {
        kind: "document", text: null, delivery_status: "failed", delivery_outcome_uncertain: true,
        attachment: { kind: "document", filename: "Расписание.pdf", size: 12, available: false },
      }),
      outgoing(204, { text: "Отказ", delivery_status: "failed" }),
      outgoing(205, {
        text: "Расписание на следующую неделю изменилось. Встреча начнётся в двенадцать часов.",
        delivery_status: "failed", delivery_outcome_uncertain: true,
      }),
    ];
    const campaignRecipient = (user_id, full_name, status, delivery_outcome_uncertain) => ({
      user_id, full_name, status, delivery_outcome_uncertain, retry_count: 0,
    });
    db.campaigns.push({
      id: 1, text: "Новое расписание", actor: 123, created_at: "2026-11-16T12:32:00Z",
      recipients: [
        campaignRecipient(1, "Анна Петрова", "sent", true),
        campaignRecipient(2, "Иван Иванов", "failed", true),
        campaignRecipient(3, "Ольга Сидорова", "failed", false),
      ],
    }, {
      id: 2, text: "Смешанные исходы", actor: 123, created_at: "2026-11-16T12:33:00Z",
      recipients: [
        campaignRecipient(1, "Анна Петрова", "sent", true),
        campaignRecipient(2, "Иван Иванов", "failed", false),
      ],
    });
    const { page, errors } = await createPage();
    await mkdir(screenshots, { recursive: true });

    const retryLayouts = [];
    const failedChatLayouts = [];
    const capture = async (screen, selectors, warning, retry) => {
      for (const theme of ["light", "dark"]) {
        await page.evaluate((value) => {
          window.Telegram.WebApp.colorScheme = value;
          for (const callback of window.Telegram.WebApp.__callbacks.themeChanged || []) callback();
        }, theme);
        for (const width of [320, 390, 768, 1280]) {
          await page.setViewportSize({ width, height: 844 });
          assert.equal(await page.locator(":root").getAttribute("data-theme"), theme);
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
          for (const selector of selectors) {
            assert.equal(await page.locator(selector).evaluateAll((nodes) =>
              nodes.every((node) => node.scrollWidth <= node.clientWidth + 1)), true);
          }
          if (screen === "chat") {
            failedChatLayouts.push({
              theme, width,
              rows: await page.locator(".inbox-message.has-failure").evaluateAll((messages) =>
                messages.map((message) => {
                  const content = [...message.querySelectorAll(":scope > :not(.inbox-message-actions)")];
                  const bubble = message.getBoundingClientRect();
                  const paddingRight = Number.parseFloat(getComputedStyle(message).paddingRight);
                  const actions = message.querySelector(".inbox-message-actions").getBoundingClientRect();
                  const retry = message.querySelector(".inbox-retry-action").getBoundingClientRect();
                  return {
                    belowContent: content.every((node) => node.getBoundingClientRect().bottom <= actions.top),
                    insideBubble: actions.left >= bubble.left && actions.right <= bubble.right &&
                      actions.bottom <= bubble.bottom,
                    alignedRight: Math.abs(bubble.right - retry.right - paddingRight) < 1,
                  };
                })),
            });
            await retry.scrollIntoViewIfNeeded();
          } else {
            const scroll = page.locator("#inbox-campaign-history-screen .inbox-scroll");
            await scroll.evaluate((node) => { node.scrollTop = 0; });
            await page.locator('[data-campaign-id="1"]').focus();
            await page.keyboard.press("Tab");
            assert.equal(await retry.evaluate((node) => document.activeElement === node), true);
            await scroll.evaluate((node) => { node.scrollTop = node.scrollHeight; });
            const boundary = await scroll.boundingBox();
            const button = await retry.boundingBox();
            assert.ok(boundary && button && button.y + button.height + 8 <= boundary.y + boundary.height);
          }
          const warningBox = await warning.count() ? await warning.boundingBox() : null;
          const retryBox = await retry.boundingBox();
          retryLayouts.push(Boolean(warningBox && retryBox && warningBox.y >= 0 &&
            retryBox.y >= warningBox.y + warningBox.height && retryBox.y + retryBox.height <= 844));
          await page.screenshot({ path: resolve(screenshots, `delivery-${screen}-${theme}-${width}.png`) });
        }
      }
    };

    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    const attachment = page.locator('[data-inbox-message="203"]');
    const chatWarning = attachment.locator(".inbox-delivery-warning");
    const chatRetry = attachment.getByRole("button", { name: "Отправить заново" });
    await chatRetry.focus();
    await capture("chat", [".inbox-delivery-warning"], chatWarning, chatRetry);
    const chatWarnings = await page.locator(".inbox-delivery-warning").allTextContents();
    const chatDescription = await chatRetry.getAttribute("aria-describedby");
    const chatWarningId = await chatWarning.getAttribute("id");
    const cleanChatDescription = await page.locator('[data-inbox-retry="204"]').getAttribute("aria-describedby");

    await page.locator("#inbox-back").click();
    await page.locator("#inbox-campaign-history").click();
    await page.locator('[data-campaign-id="1"]').click();
    const campaignRetry = page.getByRole("button", { name: "Повторить неуспешные" });
    const campaignWarning = page.locator("#campaign-retry-warning");
    await campaignRetry.focus();
    await capture("campaign", [".campaign-history-item small", ".campaign-delivery-warning", "#campaign-retry-warning"],
      campaignWarning, campaignRetry);

    assert.deepEqual(chatWarnings, [
      "Возможен дубль: исход одной из попыток неизвестен.", chatRetryWarning, chatRetryWarning,
    ]);
    for (const { theme, width, rows } of failedChatLayouts) {
      assert.deepEqual(rows, Array(3).fill({ belowContent: true, insideBubble: true, alignedRight: true }),
        `Кнопки повтора не перекрывают сообщение при ${width}px, ${theme}`);
    }
    assert.ok(chatWarningId);
    assert.equal(chatDescription, chatWarningId);
    assert.equal(cleanChatDescription, null);
    assert.match(await page.locator('[data-campaign-id="1"]').innerText(), /Неизвестный исход · 2/);
    assert.equal(await campaignWarning.innerText(), campaignRetryWarning);
    assert.equal(await campaignRetry.getAttribute("aria-describedby"), "campaign-retry-warning");
    assert.ok(retryLayouts.every(Boolean));

    await page.locator('[data-campaign-id="2"]').click();
    await campaignRetry.waitFor();
    assert.equal(await page.locator("#campaign-detail-id").innerText(), "#2");
    assert.equal(await campaignWarning.isVisible(), false);
    assert.equal(await campaignRetry.getAttribute("aria-describedby"), null);

    await page.locator('[data-campaign-id="1"]').click();
    await campaignWarning.waitFor();
    await campaignRetry.click();
    await page.locator('[data-campaign-id="1"]').getByText(/В работе · 2/).waitFor();
    assert.equal(await campaignWarning.isVisible(), false);
    assert.equal(await page.locator("#campaign-retry-button").getAttribute("aria-describedby"), null);
    assert.deepEqual(db.campaigns[0].recipients.map((recipient) => recipient.status), ["sent", "queued", "queued"]);
    assert.deepEqual(errors, []);
  });
});

test("08: retry a failed reply preserves its address and an independent draft", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.messages.push({
      ...incoming(210), direction: "outgoing", text: "Ошибка ответа",
      telegram_message_id: null, delivery_status: "failed", reply_to_message_id: 202,
    });
    const { page } = await createPage(123, 390);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-reply="201"]').click();
    const composer = page.locator("#inbox-text");
    await page.locator("#inbox-file").setInputFiles({
      name: "draft.txt", mimeType: "text/plain", buffer: Buffer.from("independent draft file"),
    });
    await composer.fill("Независимый черновик");
    await composer.evaluate((field) => field.setSelectionRange(3, 7));
    const baseline = process.env.TOPSBOT_RETRY_CAPTURE;
    if (baseline) {
      await mkdir(screenshots, { recursive: true });
      for (const theme of ["light", "dark"]) {
        await page.evaluate((theme) => {
          window.Telegram.WebApp.colorScheme = theme;
          for (const callback of window.Telegram.WebApp.__callbacks.themeChanged || []) callback();
        }, theme);
        for (const width of [320, 390, 768, 1280]) {
          await page.setViewportSize({ width, height: 844 });
          assert.equal(await page.locator("#inbox-dialog").evaluate((node) =>
            node.scrollWidth <= node.clientWidth), true, `${theme}/${width}`);
          await page.screenshot({ path: resolve(screenshots, `08-${baseline}-${theme}-${width}.png`) });
        }
      }
    }

    const nextPost = page.waitForRequest((request) => request.method() === "POST" &&
      request.url().endsWith("/conversations/11/messages"));
    await page.locator('[data-inbox-retry="210"]').click();
    const request = await nextPost;
    await composer.evaluate((field) => field.focus());
    assert.deepEqual({
      payload: request.postDataJSON(),
      draft: await composer.inputValue(),
      selection: await composer.evaluate((field) => [field.selectionStart, field.selectionEnd]),
      reply: await page.locator("#inbox-reply").textContent(),
      attachment: await page.locator("#inbox-file").evaluate((field) => field.files[0]?.name),
    }, {
      payload: { text: "Ошибка ответа", reply_to_message_id: 202 },
      draft: "Независимый черновик", selection: [3, 7],
      reply: "Ответ на: Входящее 201×", attachment: "draft.txt",
    });
    assert.ok(request.headers()["idempotency-key"]);
  });
});

test("failed reply retry locks the source across double-click, SSE and A–B–A", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.messages.push({
      ...incoming(210), direction: "outgoing", text: "Ошибка ответа",
      telegram_message_id: null, delivery_status: "failed", reply_to_message_id: 202,
    });
    const { page } = await createPage();
    const messages = page.locator("#inbox-history");
    const convo = (name) => page.locator("#inbox-conversations").getByText(name);
    let release, posted;
    const gate = new Promise((resolve) => { release = resolve; });
    const started = new Promise((resolve) => { posted = resolve; });
    let count = 0;
    await page.route("**/api/admin/conversations/11/messages", async (route) => {
      if (route.request().method() !== "POST") return route.fallback();
      count += 1;
      const body = route.request().postDataJSON();
      const requestKey = route.request().headers()["idempotency-key"];
      const queued = { ...db.messages.at(-1), id: 300, ...body,
        own_request_key: requestKey, author_admin_telegram_id: 123, delivery_status: "queued" };
      db.messages.push({ ...queued, delivery_status: "sent", telegram_message_id: 900 });
      posted(body);
      await gate;
      await route.fulfill({ status: 202, json: { message: queued } });
    });
    try {
      await page.locator("#inbox-open").click();
      await convo("Анна Петрова").click();
      const retry = page.locator('[data-inbox-retry="210"]');
      await retry.waitFor();
      await retry.evaluate((button) => { button.focus(); button.click(); button.click(); });
      assert.deepEqual(await started, { text: "Ошибка ответа", reply_to_message_id: 202 });
      await page.locator("#inbox-back").click();
      await convo("Иван Иванов").click();
      await page.locator("#inbox-text").fill("Черновик Ивана");
      await page.locator("#inbox-back").click();
      await convo("Анна Петрова").click();
      await page.locator('[data-inbox-reply="201"]').click();
      await page.locator("#inbox-text").fill("Новый черновик Анны");
      await page.locator("#inbox-text").evaluate((field) => field.setSelectionRange(2, 6));
      await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
      assert.equal(await retry.count(), 0);
      release();
      await messages.locator('[data-inbox-message="300"]').getByText("Отправлено").waitFor();
      assert.equal(count, 1);
      assert.equal(await messages.locator('[data-inbox-message="300"]').count(), 1);
      assert.equal(await page.locator("#inbox-text").inputValue(), "Новый черновик Анны");
      assert.deepEqual(await page.locator("#inbox-text").evaluate((field) =>
        [field.selectionStart, field.selectionEnd]), [2, 6]);
      assert.match(await page.locator("#inbox-reply").textContent(), /Входящее 201/);
      assert.equal(await page.locator("#inbox-text").evaluate((node) => node === document.activeElement), true);
    } finally { release(); }
  });
});

test("attachment retry replays the exact lost upload, then uses a new key after server failure", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.legacyHistory = true;
    const { page } = await createPage();
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-reply="202"]').click();
    const composerFile = page.locator("#inbox-file");
    const composer = page.locator("#inbox-text");
    db.failUpload = true;
    await composerFile.setInputFiles({
      name: "original.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.7\noriginal"),
    });
    await composer.fill("Исходная подпись");
    await page.locator("#inbox-send").click();
    await page.locator("#inbox-history").getByText("Результат неизвестен").waitFor();
    const [firstKey, first] = [...db.uploadByKey.entries()][0];
    await composerFile.setInputFiles({
      name: "draft.txt", mimeType: "text/plain", buffer: Buffer.from("independent draft file"),
    });
    await composer.fill("Новый черновик");
    await page.locator('[data-inbox-reply="201"]').click();
    await page.locator(`[data-inbox-retry="pending-${firstKey}"]`).click();
    await page.locator('[data-inbox-message="300"]').waitFor();
    const uploads = () => db.requests.filter((r) => r.path.endsWith("/attachments") && r.method === "POST");
    assert.deepEqual(uploads().map((r) => r.key), [firstKey, firstKey]);
    assert.equal(first.reply, "202");
    assert.equal(first.filename, "original.pdf");
    assert.equal(first.caption, "Исходная подпись");

    first.message.delivery_status = "failed";
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await page.locator('[data-inbox-retry="300"]').click();
    await page.locator('[data-inbox-message="301"]').waitFor();
    assert.equal(uploads().length, 3);
    const newKey = uploads()[2].key;
    assert.notEqual(newKey, firstKey);
    const second = db.uploadByKey.get(newKey);
    assert.deepEqual([second.filename, second.caption, second.reply],
      ["original.pdf", "Исходная подпись", "202"]);
    assert.ok(second.raw.includes("%PDF-1.7\noriginal"));
    assert.equal(await composer.inputValue(), "Новый черновик");
    assert.match(await page.locator("#inbox-reply").textContent(), /Входящее 201/);
    assert.equal(await composerFile.evaluate((field) => field.files[0]?.name), "draft.txt");
  });
});

test("lost attachment and unavailable quote require explicit confirmation without touching draft", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.messages.push({
      ...incoming(210), direction: "outgoing", text: null, kind: "document",
      caption: "Исходная подпись", delivery_status: "failed",
      reply_to_message_id: 205, delivery_error_code: "reply_unavailable",
      delivery_outcome_uncertain: true,
      attachment: { kind: "document", filename: "original.pdf", size: 15, available: false },
    });
    const { page } = await createPage();
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    const composer = page.locator("#inbox-text");
    await composer.fill("Новый черновик");
    const retry = page.locator('[data-inbox-retry="210"]');
    const review = page.getByRole("dialog", { name: "Повторная отправка" });
    const confirm = review.getByRole("button", { name: "Отправить без цитаты" });
    await retry.click();
    await review.getByText("Получатель: Анна Петрова").waitFor();
    assert.match(await review.textContent(), /Исходная подпись.*Исходная цитата недоступна.*Повтор может создать дубль/s);
    assert.equal(await confirm.isDisabled(), true);
    await review.getByRole("button", { name: "Отмена" }).click();
    assert.equal(db.uploadByKey.size, 0);
    assert.equal(await composer.inputValue(), "Новый черновик");
    await retry.click();
    await review.locator("input").setInputFiles({
      name: "wrong.jpg", mimeType: "image/jpeg", buffer: Buffer.from([255, 216, 255, 217]),
    });
    assert.equal(await confirm.isDisabled(), true);
    await review.locator("input").setInputFiles({
      name: "replacement.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.7\nchosen"),
    });
    await review.getByText("Выбран файл: replacement.pdf").waitFor();
    assert.equal(await confirm.isEnabled(), true);
    assert.equal(db.uploadByKey.size, 0);

    if (process.env.TOPSBOT_RETRY_CAPTURE) {
      await mkdir(screenshots, { recursive: true });
      for (const theme of ["light", "dark"]) {
        await page.evaluate((theme) => {
          window.Telegram.WebApp.colorScheme = theme;
          for (const callback of window.Telegram.WebApp.__callbacks.themeChanged || []) callback();
        }, theme);
        for (const width of [320, 390, 768, 1280]) {
          await page.setViewportSize({ width, height: 844 });
          assert.equal(await review.evaluate((node) => node.scrollWidth <= node.clientWidth), true, `${theme}/${width}`);
          await page.screenshot({ path: resolve(screenshots, `retry-confirm-${theme}-${width}.png`) });
        }
      }
    }
    await confirm.click();
    await page.locator('[data-inbox-message="300"]').waitFor();
    assert.equal(db.uploadByKey.size, 1);
    const upload = [...db.uploadByKey.values()][0];
    assert.deepEqual([upload.filename, upload.caption, upload.reply],
      ["replacement.pdf", "Исходная подпись", null]);
    assert.ok(upload.raw.includes("%PDF-1.7\nchosen"));
    assert.equal(await composer.inputValue(), "Новый черновик");
  });
});

test("404 for an old quote never retries as ordinary text until confirmed", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.messages.push({
      ...incoming(210), direction: "outgoing", text: "Ответ со старой цитатой",
      telegram_message_id: null, delivery_status: "failed", reply_to_message_id: 205,
    });
    const { page } = await createPage();
    const attempts = [];
    await page.route("**/api/admin/conversations/11/messages", (route) => {
      if (route.request().method() !== "POST") return route.fallback();
      const request = route.request();
      const payload = request.postDataJSON();
      attempts.push({ payload, key: request.headers()["idempotency-key"] });
      if (payload.reply_to_message_id != null)
        return route.fulfill({ status: 404, json: { detail: "reply message not found in conversation" } });
      return route.fallback();
    });
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-retry="210"]').click();
    await page.locator("#inbox-retry-status").getByText(/цитата недоступна/).waitFor();
    assert.equal(attempts.length, 1);
    assert.deepEqual(attempts[0].payload, { text: "Ответ со старой цитатой", reply_to_message_id: 205 });
    await page.locator(`[data-inbox-retry="pending-${attempts[0].key}"]`).click();
    const review = page.getByRole("dialog", { name: "Повторная отправка" });
    await review.getByRole("button", { name: "Отмена" }).click();
    assert.equal(attempts.length, 1);
    await page.locator(`[data-inbox-retry="pending-${attempts[0].key}"]`).click();
    await review.getByRole("button", { name: "Отправить без цитаты" }).click();
    await page.locator('[data-inbox-message="300"]').waitFor();
    assert.equal(attempts.length, 2);
    assert.deepEqual(attempts[1].payload, { text: "Ответ со старой цитатой" });
    assert.notEqual(attempts[1].key, attempts[0].key);
  });
});

test("mixed API versions distinguish missing reply metadata from an explicit null", async () => {
  await withBackend(async ({ db, createPage }) => {
    const composerName = "Независимый черновик";
    const failed = {
      ...incoming(210), direction: "outgoing", telegram_message_id: null,
      delivery_status: "failed", reply_to_telegram_message_id: null,
    };
    const file = {
      kind: "document", text: null, caption: "Подпись к файлу",
      attachment: { kind: "document", filename: "original.pdf", available: false },
    };
    db.messages.push(
      { ...failed, text: "Старый текст" },
      { ...failed, ...file, id: 211, delivery_outcome_uncertain: true },
      { ...failed, id: 212, text: "Обычный текст", reply_to_message_id: null },
      { ...failed, ...file, id: 213, reply_to_message_id: null },
    );
    for (const theme of ["light", "dark"]) {
      const { page } = await createPage(123, 320);
      await page.evaluate((theme) => {
        window.Telegram.WebApp.colorScheme = theme;
        for (const callback of window.Telegram.WebApp.__callbacks.themeChanged || []) callback();
      }, theme);
      await page.locator("#inbox-open").click();
      await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
      const composer = page.locator("#inbox-text");
      await composer.fill(composerName);
      const review = page.getByRole("dialog", { name: "Повторная отправка" });
      const cancel = review.getByRole("button", { name: "Отмена" });
      const uploads = () => db.requests.filter((r) => r.method === "POST" && r.path.endsWith("/attachments"));
      const sends = () => db.requests.filter((r) => r.method === "POST" && r.path.endsWith("/messages"));
      const initial = { uploads: uploads().length, sends: sends().length };
      const waitIdle = () => page.waitForFunction(() => !document.querySelector("#inbox-send").disabled);
      const retry = (id) => page.locator(`[data-inbox-retry="${id}"]`);
      const openWithKeyboard = async (id) => {
        await waitIdle();
        await retry(id).press("Enter");
        await review.waitFor();
        await page.waitForFunction(() => document.activeElement?.id === "inbox-retry-cancel");
      };
      const oldWarning = "Старая версия истории не сообщает, была ли цитата.";
      await openWithKeyboard(210);
      await review.getByText(oldWarning, { exact: true }).waitFor();
      assert.equal(await review.getAttribute("aria-describedby"), "inbox-retry-quote");
      assert.deepEqual({ uploads: uploads().length, sends: sends().length }, initial);
      await cancel.press("Escape");
      await review.waitFor({ state: "hidden" });
      assert.equal(await retry(210).evaluate((node) => node === document.activeElement), true);
      await openWithKeyboard(210);
      let posted = page.waitForRequest((req) => req.method() === "POST" && req.url().endsWith("/messages"));
      await review.getByRole("button", { name: "Отправить без цитаты" }).click();
      assert.deepEqual((await posted).postDataJSON(), { text: "Старый текст" });
      await retry(210).waitFor({ state: "detached" });

      await openWithKeyboard(211);
      await review.getByText(oldWarning, { exact: true }).waitFor();
      await review.getByText(/Повтор может создать дубль/).waitFor();
      assert.equal(await review.getAttribute("aria-describedby"), "inbox-retry-quote inbox-retry-uncertain");
      const withoutQuote = review.getByRole("button", { name: "Отправить без цитаты" });
      assert.equal(await withoutQuote.isDisabled(), true);
      const selectedFile = { name: "original.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.7\nfile") };
      await review.locator("input").setInputFiles(selectedFile);
      assert.equal(await uploads().length, initial.uploads);
      if (process.env.TOPSBOT_RETRY_CAPTURE) {
        await mkdir(screenshots, { recursive: true });
        await page.screenshot({ path: resolve(screenshots, `retry-legacy-${theme}-320.png`) });
      }
      await withoutQuote.click();
      await retry(211).waitFor({ state: "detached" });
      await waitIdle();

      posted = page.waitForRequest((req) => req.method() === "POST" && req.url().endsWith("/messages"));
      await retry(212).click();
      assert.deepEqual((await posted).postDataJSON(), { text: "Обычный текст" });
      await retry(212).waitFor({ state: "detached" });
      assert.equal(await review.isVisible(), false);

      await openWithKeyboard(213);
      await review.getByText("Без цитаты", { exact: true }).waitFor();
      assert.equal(await review.getByText(oldWarning).count(), 0);
      await review.locator("input").setInputFiles(selectedFile);
      await review.getByRole("button", { name: "Отправить заново" }).click();
      await retry(213).waitFor({ state: "detached" });
      await waitIdle();
      assert.deepEqual({ uploads: uploads().length, sends: sends().length },
        { uploads: initial.uploads + 2, sends: initial.sends + 2 });
      assert.ok([...db.uploadByKey.values()].slice(-2).every((entry) => entry.reply === null));
      assert.equal(await composer.inputValue(), composerName);
      await page.close();
    }
  });
});

test("A successful keyboard replay of a lost chat response focuses the accepted row", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.legacyHistory = true;
    const { page } = await createPage(123, 320);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-message="202"]').waitFor();
    db.failSend = true;
    await page.locator('[data-inbox-reply="202"]').press("Enter");
    await page.locator("#inbox-text").fill("Синтетический ответ с потерянным HTTP");
    await page.locator("#inbox-send").press("Enter");
    const retry = page.locator('[data-inbox-retry^="pending-"]');
    await retry.waitFor();
    const feedback = page.locator("#inbox-compose-status");
    await feedback.getByText(/Сервер не подтвердил отправку/).waitFor();
    const key = (await retry.getAttribute("data-inbox-retry")).slice("pending-".length);
    await page.locator("#inbox-text").fill("Другой черновик");
    await retry.press("Enter");
    const confirmed = db.sendByKey.get(key);
    assert.ok(confirmed);
    const accepted = page.locator(`[data-inbox-message="${confirmed.id}"]`);
    await accepted.waitFor();
    assert.equal(await accepted.evaluate((node) => node === document.activeElement), true);
    const attempts = db.requests.filter((item) =>
      item.method === "POST" && item.path === "/api/admin/conversations/11/messages");
    assert.deepEqual(attempts.map((item) => item.key), [key, key]);
    assert.equal(confirmed.reply_to_message_id, 202);
    assert.equal(await page.locator("#inbox-text").inputValue(), "Другой черновик");
    assert.equal(await feedback.textContent(), "");
  });
});

async function retryReviewContents(page) {
  return page.locator("#inbox-retry-dialog").evaluate((dialog) => ({
    text: ["recipient", "body", "quote", "original-file", "file-status"].map((id) =>
      dialog.querySelector("#inbox-retry-" + id).textContent),
    file: dialog.querySelector("#inbox-retry-file").files.length,
    references: [...dialog.querySelectorAll("[href], [src], [aria-describedby]")].length +
      Number(dialog.hasAttribute("aria-describedby")),
  }));
}

const emptyRetryReview = { text: ["", "", "", "", ""], file: 0, references: 0 };

test("Canceling a file retry after SSE focuses the replacement retry button", async () => {
  await withBackend(async ({ db, createPage }) => {
    const message = {
      ...incoming(210), direction: "outgoing", kind: "document", text: null, caption: "Синтетическая подпись",
      delivery_status: "failed", reply_to_message_id: 205, delivery_error_code: "reply_unavailable",
      delivery_outcome_uncertain: true,
      attachment: { kind: "document", filename: "original.pdf", size: 15, available: false },
    };
    db.messages.push(message);
    const { page } = await createPage(123, 320);
    await page.setViewportSize({ width: 320, height: 480 });
    await page.evaluate(() => {
      window.Telegram.WebApp.viewportHeight = innerHeight;
      for (const callback of window.Telegram.WebApp.__callbacks.viewportChanged || []) callback();
    });
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    const retry = page.locator('[data-inbox-retry="210"]');
    await retry.press("Enter");
    const review = page.getByRole("dialog", { name: "Повторная отправка" });
    const cancel = review.getByRole("button", { name: "Отмена" });
    assert.equal(await cancel.evaluate((node) => node === document.activeElement), true);
    await review.locator("input").setInputFiles({
      name: "chosen.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.7\nbody"),
    });
    const send = review.getByRole("button", { name: "Отправить без цитаты" });
    assert.equal(await send.isEnabled(), true);
    await send.focus();
    const box = await send.boundingBox();
    const dialogBox = await review.boundingBox();
    assert.ok(box.y >= dialogBox.y && box.y + box.height <= dialogBox.y + dialogBox.height + 1);
    assert.equal(await send.getAttribute("aria-describedby"),
      "inbox-retry-recipient inbox-retry-quote inbox-retry-uncertain");
    message.caption = "Подпись изменилась в истории";
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await page.locator('[data-inbox-message="210"]').getByText("Подпись изменилась в истории").waitFor();
    assert.equal(await send.evaluate((node) => node === document.activeElement), true);
    await page.keyboard.press("Escape");
    await review.waitFor({ state: "hidden" });
    assert.equal(db.uploadByKey.size, 0);
    assert.deepEqual(await retryReviewContents(page), emptyRetryReview);
    assert.equal(await retry.evaluate((node) => node === document.activeElement), true);
  });
});

test("revoked access clears already populated retry review and its selected file", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.messages.push({
      ...incoming(210), direction: "outgoing", kind: "document", text: null,
      caption: "Синтетическая личная подпись", reply_to_message_id: 202,
      author_admin_telegram_id: 555, delivery_status: "failed", delivery_outcome_uncertain: true,
      attachment: { kind: "document", filename: "original.pdf", available: false },
    });
    const { page } = await createPage(555, 320);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-retry="210"]').press("Enter");
    const modal = page.locator("#inbox-retry-dialog");
    await modal.locator("input").setInputFiles({
      name: "chosen.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.7\nbody"),
    });
    assert.deepEqual(await retryReviewContents(page), {
      text: ["Получатель: Анна Петрова", "Подпись: Синтетическая личная подпись", "Цитата: Входящее 202",
        "Выберите файл. Исходный: original.pdf", "Выбран файл: chosen.pdf"],
      file: 1, references: 2,
    });
    db.granted.delete(555);
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await page.locator("#inbox-open").waitFor({ state: "hidden" });
    await modal.waitFor({ state: "hidden" });
    assert.deepEqual(await retryReviewContents(page), emptyRetryReview);
    assert.equal(db.uploadByKey.size, 0);
  });
});

test("keyboard retry of a server failure moves focus from the source to the accepted history row", async () => {
  await withBackend(async ({ db, createPage }) => {
    for (const [id, uncertain] of [[210, true], [211, false]]) {
      db.messages.push({
        ...incoming(id), direction: "outgoing", text: "Синтетический ответ " + id,
        telegram_message_id: null, delivery_status: "failed", reply_to_message_id: 202,
        delivery_outcome_uncertain: uncertain,
      });
    }
    const { page } = await createPage(123, 320);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    for (const [source, replacement] of [[210, 300], [211, 301]]) {
      await page.locator(`[data-inbox-retry="${source}"]`).press("Enter");
      if (source === 210) {
        const modal = page.getByRole("dialog", { name: "Повторная отправка" });
        await modal.getByRole("button", { name: "Отправить заново" }).press("Enter");
      }
      const accepted = page.locator(`[data-inbox-message="${replacement}"]`);
      await accepted.waitFor();
      assert.equal(await accepted.evaluate((node) => node === document.activeElement), true);
    }
  });
});

test("replaying one send preserves another pending error until SSE confirms its delivery", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page } = await createPage(123, 320);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    const composer = page.locator("#inbox-text");
    const feedback = page.locator("#inbox-compose-status");
    const retry = (body) => page.locator("#inbox-messages article").filter({ hasText: body })
      .locator("[data-inbox-retry]");
    for (const body of ["Первый запрос", "Второй запрос"]) {
      db.failSend = true;
      await composer.fill(body);
      await page.locator("#inbox-send").click();
      await retry(body).waitFor();
      await feedback.getByText(/Сервер не подтвердил отправку/).waitFor();
    }
    db.omitHistoryIds.add(301);
    await composer.fill("Другой черновик");
    await retry("Первый запрос").press("Enter");
    await page.locator('[data-inbox-message="300"]').waitFor();
    assert.match(await feedback.textContent(), /Сервер не подтвердил отправку/);
    const second = [...db.sendByKey.values()].find((row) => row.id === 301);
    second.delivery_status = "sent";
    second.telegram_message_id = 901;
    db.omitHistoryIds.delete(301);
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await page.locator('[data-inbox-message="301"]').getByText("Отправлено").waitFor();
    assert.equal(await feedback.textContent(), "");
    assert.equal(await composer.inputValue(), "Другой черновик");
  });
});

test("matching history settles a lost POST as queued and keeps its attachment for a later failed delivery", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page } = await createPage(123, 320);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-reply="202"]').click();
    const composer = page.locator("#inbox-text");
    const file = page.locator("#inbox-file");
    const original = { name: "original.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.7\noriginal") };
    db.failUpload = true;
    await file.setInputFiles(original);
    await composer.fill("Исходная подпись");
    await page.locator("#inbox-send").click();
    const status = page.locator("#inbox-compose-status");
    await status.getByText(/Сервер не подтвердил отправку/).waitFor();
    await file.setInputFiles({ name: "draft.txt", mimeType: "text/plain", buffer: Buffer.from("independent") });
    await composer.fill("Независимый черновик");
    await page.locator('[data-inbox-reply="201"]').click();
    const [key, first] = [...db.uploadByKey.entries()][0];
    const accepted = page.locator('[data-inbox-message="300"]');
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await accepted.getByText("В очереди").waitFor();
    assert.equal(await status.textContent(), "");
    assert.equal(await page.locator(`[data-inbox-retry="pending-${key}"]`).count(), 0);
    assert.equal(db.uploadByKey.size, 1);

    first.message.delivery_status = "failed";
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await accepted.locator("[data-inbox-retry]").click();
    await page.locator('[data-inbox-message="301"]').getByText("В очереди").waitFor();
    const [newKey, second] = [...db.uploadByKey.entries()][1];
    assert.notEqual(newKey, key);
    assert.equal(second.reply, "202");
    assert.equal(second.filename, "original.pdf");
    assert.ok(second.raw.includes("%PDF-1.7\noriginal"));
    assert.equal(await composer.inputValue(), "Независимый черновик");
    assert.equal(await file.evaluate((node) => node.files[0]?.name), "draft.txt");
    assert.match(await page.locator("#inbox-reply").textContent(), /Входящее 201/);
  });
});

test("matching sending snapshot wins over a later POST error without claiming delivery", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page } = await createPage(123, 320);
    const held = Promise.withResolvers();
    const posted = Promise.withResolvers();
    await page.route("**/api/admin/conversations/11/messages", async (route) => {
      const request = route.request();
      if (request.method() !== "POST") return route.fallback();
      const { text } = request.postDataJSON();
      const own_request_key = request.headers()["idempotency-key"];
      db.messages.push({
        ...incoming(300), text, direction: "outgoing", author_admin_telegram_id: 123,
        telegram_message_id: null, delivery_status: "sending", own_request_key,
      });
      posted.resolve(own_request_key);
      await held.promise;
      return route.abort("failed");
    });
    try {
      await page.locator("#inbox-open").click();
      await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
      const composer = page.locator("#inbox-text");
      await composer.fill("Исходный текст");
      await page.locator("#inbox-send").click();
      const key = await posted.promise;
      await composer.fill("Новый черновик");
      await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
      const row = page.locator('[data-inbox-message="300"]');
      await row.getByText("Отправляется").waitFor();
      held.resolve();
      await page.waitForFunction(() => !document.querySelector("#inbox-send").disabled);
      assert.equal(await row.getByText("Отправлено", { exact: true }).count(), 0);
      assert.equal(await page.locator("#inbox-compose-status").textContent(), "");
      assert.equal(await page.locator(`[data-inbox-message="pending-${key}"]`).count(), 0);
      assert.equal(await composer.inputValue(), "Новый черновик");
    } finally { held.resolve(); }
  });
});

test("keyboard retry of an older row keeps pending and accepted focus visible without reading through a gap", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.messages.push({
      ...incoming(203), direction: "outgoing", text: "Синтетический ответ из начала истории",
      telegram_message_id: null, delivery_status: "failed", delivery_outcome_uncertain: true,
      reply_to_message_id: 202,
    }, ...Array.from({ length: 34 }, (_, index) => incoming(204 + index)));
    const { page } = await createPage(123, 320);
    await page.setViewportSize({ width: 320, height: 480 });
    await page.evaluate(() => {
      window.Telegram.WebApp.viewportHeight = innerHeight;
      for (const callback of window.Telegram.WebApp.__callbacks.viewportChanged || []) callback();
    });
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-message="237"]').waitFor();
    const retry = page.locator('[data-inbox-retry="203"]');
    await retry.scrollIntoViewIfNeeded();
    await retry.press("Enter");
    const holding = Promise.withResolvers();
    const started = Promise.withResolvers();
    await page.route("**/api/admin/conversations/11/messages", async (route) => {
      if (route.request().method() !== "POST") return route.fallback();
      started.resolve();
      await holding.promise;
      return route.fallback();
    });
    const checkFocus = (row) => row.evaluate((node) => {
      const view = document.querySelector("#inbox-history").getBoundingClientRect();
      const box = node.getBoundingClientRect();
      return document.activeElement === node && box.top >= view.top + 4 && box.bottom <= view.bottom - 4;
    });
    try {
      const confirmation = page.getByRole("dialog", { name: "Повторная отправка" });
      await confirmation.getByRole("button", { name: "Отправить заново" }).press("Enter");
      await started.promise;
      if (process.env.BROWSER_EVIDENCE_DIR) {
        await mkdir(screenshots, { recursive: true });
        await page.screenshot({ path: resolve(screenshots, "older-retry-pending-320x480.png") });
      }
      assert.equal(await checkFocus(page.locator('[data-inbox-message^="pending-"]')), true);
      holding.resolve();
      const accepted = page.locator('[data-inbox-message="300"]');
      await accepted.waitFor();
      if (process.env.BROWSER_EVIDENCE_DIR) {
        await page.screenshot({ path: resolve(screenshots, "older-retry-accepted-320x480.png") });
      }
      assert.equal(await checkFocus(accepted), true);
      assert.ok((db.seen.get(123).get(11) ?? 0) < 225);
    } finally { holding.resolve(); }
  });
});

test("history needs the same author, conversation and key before it reconciles a lost send", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page } = await createPage(123, 320);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    db.failSend = true;
    await page.locator("#inbox-text").fill("Текст с потерянным ответом");
    await page.locator("#inbox-send").click();
    const status = page.locator("#inbox-compose-status");
    await status.getByText(/Сервер не подтвердил отправку/).waitFor();
    const [key, row] = [...db.sendByKey.entries()][0];
    const historyPath = /\/api\/admin\/conversations\/11\/messages\?/;
    const rejectedRows = [
      { ...row, id: 401, conversation_id: 12, text: "Другой диалог" },
      { ...row, id: 402, author_admin_telegram_id: 555, text: "Другой автор" },
      { ...row, id: 403, own_request_key: "different-key", text: "Другой ключ" },
    ];
    await page.route(historyPath, (route) => route.fulfill({ json: {
      items: [incoming(201), incoming(202), ...rejectedRows],
      last_read_message_id: 202, first_unread_message_id: null, next_cursor: null,
    } }));
    const refresh = () => page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await refresh();
    await page.locator('[data-inbox-message="403"]').waitFor();
    assert.equal(await page.locator(`[data-inbox-retry="pending-${key}"]`).count(), 1);
    assert.match(await status.textContent(), /Сервер не подтвердил отправку/);
    await page.unroute(historyPath);
    await refresh();
    await page.locator('[data-inbox-message="300"]').getByText("В очереди").waitFor();
    assert.equal(await page.locator(`[data-inbox-retry="pending-${key}"]`).count(), 0);
    assert.equal(await status.textContent(), "");
  });
});

test("A send warning belongs to its current chat and is cleared by closing or losing access", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page } = await createPage(123);
    const feedback = page.locator("#inbox-compose-status");
    const openChat = async (name) => {
      await page.locator("#inbox-conversations").getByText(name).click();
      await page.locator("#inbox-conversation-name").getByText(name).waitFor();
    };
    const loseResponse = async (message) => {
      db.failSend = true;
      await page.locator("#inbox-text").fill(message);
      await page.locator("#inbox-send").click();
      await feedback.getByText(/Сервер не подтвердил отправку/).waitFor();
    };
    await page.locator("#inbox-open").click();
    await openChat("Анна Петрова");
    await loseResponse("Синтетическое сообщение с потерянным ответом");
    await page.getByRole("button", { name: "Сверить и повторить" }).waitFor();

    await page.locator("#inbox-back").click();
    assert.equal(await feedback.textContent(), "");
    await openChat("Иван Иванов");
    assert.equal(await feedback.textContent(), "");
    assert.equal(await page.locator("[data-inbox-retry]").count(), 0);

    await page.locator("#inbox-back").click();
    await openChat("Анна Петрова");
    await page.locator('[data-inbox-message="300"]').getByText("Синтетическое сообщение с потерянным ответом").waitFor();
    assert.equal(await feedback.textContent(), "");
    assert.equal(await page.locator("[data-inbox-retry]").count(), 0);

    await loseResponse("Проверка закрытия окна");
    await page.keyboard.press("Escape");
    await page.locator("#inbox-dialog").waitFor({ state: "hidden" });
    await page.waitForFunction(() => document.getElementById("inbox-compose-status").textContent === "");
    await page.locator("#inbox-open").click();
    await openChat("Анна Петрова");
    assert.equal(await feedback.textContent(), "");

    await loseResponse("Проверка отзыва доступа");
    db.granted.delete(123);
    await page.evaluate(() => window.__sse.at(-1).emit("chat.changed", { conversation_id: 11 }));
    await page.locator("#inbox-open").waitFor({ state: "hidden" });
    assert.equal(await feedback.textContent(), "");
    assert.equal(await page.locator("[data-inbox-retry]").count(), 0);
  });
});

test("A late send failure cannot add a warning after leaving and reopening the same chat", async () => {
  await withBackend(async ({ createPage }) => {
    const { page } = await createPage(123);
    const openChat = async () => {
      await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
      await page.locator('[data-inbox-message="202"]').waitFor();
    };
    const started = Promise.withResolvers();
    const held = Promise.withResolvers();
    await page.route("**/api/admin/conversations/11/messages", async (route) => {
      started.resolve();
      await held.promise;
      return route.fulfill({
        status: 503,
        json: {},
        headers: { "x-test-checkpoint": "late-send-failure-after-reopen" },
      });
    }, { times: 1 });
    try {
      await page.locator("#inbox-open").click();
      await openChat();
      await page.locator("#inbox-text").fill("Синтетическое сообщение из прежнего окна");
      await page.locator("#inbox-send").click();
      await started.promise;
      await page.locator("#inbox-back").click();
      await openChat();
    } finally {
      held.resolve();
    }
    await waitForResponseCheckpoint(page, "late-send-failure-after-reopen");
    assert.equal(await page.locator("#inbox-compose-status").textContent(), "");
    assert.equal(await page.locator('[data-inbox-message^="pending-"]').count(), 0);
  });
});

test("explicit reconciliation uses the current API receipt without a second POST", async () => {
  await withBackend(async ({ db, createPage }) => {
    const { page } = await createPage(123, 320);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-reply="202"]').click();
    const composer = page.locator("#inbox-text");
    db.failSend = true;
    await composer.fill("Ответ после потери HTTP");
    await page.locator("#inbox-send").click();
    const retry = page.getByRole("button", { name: "Сверить и повторить" });
    await retry.waitFor();
    await composer.fill("Независимый черновик");
    await retry.press("Enter");
    const accepted = page.locator('[data-inbox-message="300"]');
    await accepted.getByText("В очереди").waitFor();
    assert.equal(await accepted.evaluate((node) => node === document.activeElement), true);
    assert.equal(await composer.inputValue(), "Независимый черновик");
    assert.equal(await page.locator("#inbox-compose-status").textContent(), "");
    assert.equal(db.requests.filter((row) =>
      row.method === "POST" && row.path === "/api/admin/conversations/11/messages").length, 1);
  });
});

test("leaving during the history check cannot send from the departed chat", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.legacyHistory = true;
    const { page } = await createPage(123, 320);
    await page.locator("#inbox-open").click();
    await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
    await page.locator('[data-inbox-message="202"]').waitFor();
    db.failSend = true;
    await page.locator("#inbox-text").fill("Запрос со старым результатом");
    await page.locator("#inbox-send").click();
    const retry = page.getByRole("button", { name: "Сверить и повторить" });
    await retry.waitFor();
    const started = Promise.withResolvers();
    const released = Promise.withResolvers();
    await page.route("**/api/admin/conversations/11/messages?*", async (route) => {
      started.resolve();
      await released.promise;
      return route.fallback();
    }, { times: 1 });
    try {
      await retry.press("Enter");
      await started.promise;
      await page.locator("#inbox-back").click();
      await page.locator("#inbox-conversations").getByText("Иван Иванов").click();
      const composer = page.locator("#inbox-text");
      await composer.fill("Черновик во втором диалоге");
      released.resolve();
      await page.locator("#inbox-back").click();
      await page.locator("#inbox-conversations").getByText("Анна Петрова").click();
      await retry.waitFor();
      assert.equal(await page.locator("#inbox-compose-status").textContent(), "");
      assert.equal(db.requests.filter((row) =>
        row.method === "POST" && row.path === "/api/admin/conversations/11/messages").length, 1);
    } finally { released.resolve(); }
  });
});

test("Named inbox areas are reachable by keyboard and the last message stays visible as the viewport shrinks", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.messages.push(...Array.from({ length: 18 }, (_, index) => incoming(203 + index)));
    db.users.push(...Array.from({ length: 10 }, (_, index) => ({
      id: 20 + index, full_name: "Тестовый адресат " + (20 + index),
    })));
    const { page, errors } = await createPage();
    const opener = page.getByRole("button", { name: "Сообщения", exact: true });
    const row = page.locator('[data-inbox-conversation="11"]');
    await opener.press("Enter");
    await row.press("Enter");
    const history = page.getByRole("region", { name: "Сообщения диалога" });
    const last = history.locator('[data-inbox-message="220"]');
    await last.waitFor();
    assert.equal(await page.locator(":focus").getAttribute("id"), "inbox-conversation-name");
    await page.keyboard.press("Tab");
    assert.equal(await history.evaluate((node) => node === document.activeElement), true);
    assert.equal(await history.evaluate((node) => getComputedStyle(node).outlineStyle), "solid");

    for (const width of [320, 390, 768, 1280]) {
      await page.setViewportSize({ width, height: 844 });
      await history.press("End");
      await page.waitForFunction(() => {
        const node = document.querySelector("#inbox-history");
        return node.scrollHeight - node.clientHeight - node.scrollTop <= 2;
      });
      await page.locator("#inbox-text").focus();
      const setHeight = (height) => page.evaluate((height) => {
        const webApp = window.Telegram.WebApp;
        webApp.viewportHeight = height;
        for (const callback of webApp.__callbacks.viewportChanged) callback();
      }, height);
      await setHeight(430);
      await page.waitForFunction(() => {
        const history = document.querySelector("#inbox-history").getBoundingClientRect();
        const last = document.querySelector('[data-inbox-message="220"]').getBoundingClientRect();
        const composer = document.querySelector("#inbox-composer").getBoundingClientRect();
        return last.top >= history.top && last.bottom <= history.bottom + 1 &&
          history.bottom <= composer.top && composer.bottom <= 431;
      });
      await setHeight(844);
    }

    const resizeWindow = async (height) => {
      await page.setViewportSize({ width: 1280, height });
      await page.waitForFunction((height) =>
        document.documentElement.style.getPropertyValue("--app-viewport-height") === height + "px", height);
    };
    for (const height of [430, 844]) {
      await resizeWindow(height);
      assert.equal(await history.evaluate((node) => node.scrollHeight - node.clientHeight - node.scrollTop <= 2), true);
      const message = await last.boundingBox();
      const bounds = await history.boundingBox();
      assert.ok(message.y + message.height <= bounds.y + bounds.height + 1);
    }
    await page.locator("#inbox-text").focus();
    const earlierTop = await history.evaluate((node) => {
      node.scrollTop = 230;
      return node.scrollTop;
    });
    assert.equal(earlierTop, 230);
    for (const height of [430, 844]) {
      await resizeWindow(height);
      assert.equal(await history.evaluate((node) => node.scrollTop), earlierTop);
    }

    await page.keyboard.press("Escape");
    assert.equal(await opener.evaluate((node) => node === document.activeElement), true);
    await opener.press("Enter");
    await page.locator("#inbox-campaign-new").press("Enter");
    await chooseManual(page);
    const choices = page.getByRole("group", { name: "Найденные пользователи", exact: true });
    await choices.getByRole("checkbox").first().waitFor();
    await page.locator("#campaign-user-filter").focus();
    await page.keyboard.press("Tab");
    assert.equal(await choices.evaluate((node) => node === document.activeElement), true);
    assert.equal(await choices.evaluate((node) => getComputedStyle(node).outlineStyle), "solid");
    const options = choices.getByRole("checkbox");
    const optionCount = await options.count();
    for (let index = 0; index < optionCount; index++) await page.keyboard.press("Tab");
    const finalChoice = options.last();
    assert.equal(await finalChoice.evaluate((node) => node === document.activeElement), true);
    await page.keyboard.press("Space");
    assert.equal(await finalChoice.isChecked(), true);
    await page.keyboard.press("Escape");
    assert.equal(await opener.evaluate((node) => node === document.activeElement), true);
    assert.deepEqual(errors, []);
  });
});

test("A versioned inbox binds once and sends only the draft from the selected conversation", async () => {
  const release = "a".repeat(40);
  await withBackend(async ({ createPage, db }) => {
    const { page, errors } = await createPage();
    const path = "/miniapp/releases/" + release + "/js/inbox.js";
    await page.evaluate(async (entry) => {
      const { bindInbox } = await import(entry);
      bindInbox();
      bindInbox();
    }, path);
    const opener = page.locator("#inbox-open");
    const composer = page.locator("#inbox-text");
    const back = page.locator("#inbox-back");
    const row = (id) => page.locator('[data-inbox-conversation="' + id + '"]');
    const requestsFor = (id, suffix, method) => db.requests.filter((entry) =>
      entry.method === method && entry.path.endsWith("/conversations/" + id + "/" + suffix));
    await opener.press("Enter");
    await row(11).press("Enter");
    await page.locator('[data-inbox-reply="201"]').click();
    await composer.fill("Черновик первого диалога");
    await page.locator("#inbox-file").setInputFiles({
      name: "draft.txt", mimeType: "text/plain", buffer: Buffer.from("synthetic draft"),
    });
    await back.click();
    await row(12).press("Enter");
    await page.getByText("Сообщений пока нет.", { exact: true }).waitFor();
    assert.equal(await composer.inputValue(), "");
    assert.equal(await page.locator("#inbox-reply").textContent(), "");
    assert.equal(await page.locator("#inbox-file").evaluate((file) => file.files.length), 0);
    assert.equal(requestsFor(11, "messages", "GET").length, 1);
    assert.equal(requestsFor(12, "messages", "GET").length, 1);

    await composer.fill("Сообщение второго диалога");
    await page.locator("#inbox-send").press("Enter");
    await page.locator('[data-inbox-message="300"]').waitFor();
    assert.equal(requestsFor(12, "messages", "POST").length, 1);
    assert.equal(requestsFor(11, "messages", "POST").length, 0);
    assert.equal(requestsFor(11, "attachments", "POST").length, 0);
    assert.equal(db.messages.find((message) => message.id === 300).text, "Сообщение второго диалога");
    assert.equal(await page.evaluate(() => window.Telegram.WebApp.BackButton.listenerCount), 1);
    await page.keyboard.press("Escape");
    await page.waitForFunction(() => window.Telegram.WebApp.BackButton.listenerCount === 0);
    assert.deepEqual(errors, []);
  }, { release });
});

test("A queued close preserves the reopened inbox campaign and releases its BackButton on Escape", async () => {
  await withBackend(async ({ createPage }) => {
    const { page, errors } = await createPage();
    const opener = page.locator("#inbox-open");
    await opener.press("Enter");
    await page.locator('[data-inbox-conversation="11"]').press("Enter");
    await page.locator('[data-inbox-message="202"]').waitFor();

    const reopened = await page.evaluate(() => new Promise((resolve) => {
      const dialog = document.getElementById("inbox-dialog");
      dialog.close();
      document.getElementById("inbox-open").click();
      document.getElementById("inbox-campaign-new").click();
      dialog.addEventListener("close", () => resolve({
        open: dialog.open,
        active: document.activeElement?.id,
        backListeners: window.Telegram.WebApp.BackButton.listenerCount,
      }), { once: true });
    }));

    assert.deepEqual(reopened, { open: true, active: "inbox-title", backListeners: 1 });
    await chooseManual(page);
    const choices = page.getByRole("group", { name: "Найденные пользователи", exact: true });
    const first = choices.getByRole("checkbox").first();
    await first.waitFor();
    await first.press("Space");
    assert.equal(await first.isChecked(), true);

    await page.keyboard.press("Escape");
    await page.waitForFunction(() => window.Telegram.WebApp.BackButton.listenerCount === 0);
    assert.equal(await page.locator("#inbox-dialog").isVisible(), false);
    assert.equal(await opener.evaluate((node) => node === document.activeElement), true);
    assert.deepEqual(errors, []);
  });
});

test("A queued inbox close preserves external focus and restores the opener when focus is lost", async () => {
  await withBackend(async ({ createPage }) => {
    const { page, errors } = await createPage();
    const opener = page.locator("#inbox-open");
    const row = page.locator('[data-inbox-conversation="11"]');
    for (const moveFocus of [true, false]) {
      await opener.press("Enter");
      await row.press("Enter");
      await page.locator('[data-inbox-message="202"]').waitFor();

      const closed = await page.evaluate((moveFocus) => new Promise((resolve) => {
        const dialog = document.getElementById("inbox-dialog");
        const opener = document.getElementById("inbox-open");
        const next = document.querySelector('[data-mobile-view="users"]');
        dialog.close();
        if (moveFocus) next.focus();
        else document.activeElement.blur();
        const focusBeforeCloseEvent = document.activeElement;
        dialog.addEventListener("close", () => resolve({
          focusMoved: focusBeforeCloseEvent === (moveFocus ? next : document.body),
          focusPreserved: document.activeElement === (moveFocus ? next : opener),
          open: dialog.open,
          backListeners: window.Telegram.WebApp.BackButton.listenerCount,
        }), { once: true });
      }), moveFocus);

      assert.deepEqual(closed, { focusMoved: true, focusPreserved: true, open: false, backListeners: 0 });
    }
    assert.deepEqual(errors, []);
  });
});

test("Telegram themeChanged keeps attachment text and action fills readable for custom colors", async () => {
  await withBackend(async ({ db, createPage }) => {
    db.messages.push({
      ...incoming(203),
      kind: "document",
      attachment: {
        kind: "document", filename: "пример.txt", size: 12, mime_type: "text/plain", available: true,
      },
    });
    const { page } = await createPage();
    await page.locator("#inbox-open").click();
    await page.locator('[data-inbox-conversation="11"]').click();
    await page.getByRole("button", { name: /пример\.txt/ }).waitFor();

    const cases = [
      { dark: false, bg: "#fff1ea", surface: "#ffece3", field: "#ffeedf", accent: "#ead3ca" },
      { dark: true, bg: "#292033", surface: "#342840", field: "#30253c", accent: "#613967" },
      { dark: false, bg: "#fff1ea", surface: "#100f1a", field: "#ffeedf", accent: "#ead3ca" },
    ];
    for (const { dark, bg, surface, field, accent } of cases) {
      const pairs = await page.evaluate(({ dark, bg, surface, field, accent }) => {
        const app = window.Telegram.WebApp;
        app.colorScheme = dark ? "dark" : "light";
        app.themeParams = {
          bg_color: bg, secondary_bg_color: surface, section_bg_color: field,
          text_color: field, hint_color: bg, button_color: accent, button_text_color: accent,
        };
        for (const callback of app.__callbacks.themeChanged) callback();
        return ["[data-inbox-download]", ".inbox-message-body", "#inbox-send"].map((selector) => {
          const element = document.querySelector(selector);
          const fill = element.closest(selector === ".inbox-message-body" ? ".inbox-message" : selector);
          return [getComputedStyle(element).color, getComputedStyle(fill).backgroundColor];
        });
      }, { dark, bg, surface, field, accent });
      const luminance = (css) => css.match(/\d+/g).reduce((sum, channel, index) => {
        const value = Number(channel) / 255;
        const linear = value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
        return sum + linear * [0.2126, 0.7152, 0.0722][index];
      }, 0);
      for (const [ink, fill] of pairs) {
        const levels = [luminance(ink), luminance(fill)].sort((a, b) => a - b);
        assert.ok((levels[1] + 0.05) / (levels[0] + 0.05) >= 4.5, ink + " over " + fill);
      }
      const selectedAccent = accent.slice(1).match(/../g).map((hex) => parseInt(hex, 16));
      assert.equal(pairs[2][1], "rgb(" + selectedAccent.join(", ") + ")");
    }
  });
});

test("Photo close has its own two-color keyboard focus indicator", async () => {
  await withBackend(async ({ db, createPage }) => {
    const image = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScL1swAAAABJRU5ErkJggg==", "base64");
    db.messages.push({
      ...incoming(203), kind: "photo", text: null,
      attachment: { kind: "photo", size: image.length, mime_type: "image/png", available: true, width: 1, height: 1 },
    });
    db.media.set(203, { type: "image/png", content: image });
    const { page } = await createPage(123, 390);
    await page.evaluate(() => {
      const app = window.Telegram.WebApp;
      app.themeParams = { button_color: "#16191d" };
      for (const callback of app.__callbacks.themeChanged) callback();
    });

    await page.locator("#inbox-open").press("Enter");
    await page.locator('[data-inbox-conversation="11"]').press("Enter");
    const photo = page.locator('[data-inbox-view-photo="203"]');
    await photo.locator('img[src^="blob:"]').waitFor();
    await photo.press("Enter");
    const close = page.getByRole("button", { name: "Закрыть просмотр" });
    await close.waitFor();
    assert.equal(await close.evaluate((node) => node === document.activeElement), true);
    const indicator = await close.evaluate((node) => {
      const style = getComputedStyle(node);
      return [node.matches(":focus-visible"), style.outline, style.boxShadow];
    });
    assert.deepEqual(indicator, [true, "rgb(255, 255, 255) solid 2px", "rgb(0, 0, 0) 0px 0px 0px 4px"]);
    const bounds = await close.boundingBox();
    const modal = await page.locator("#inbox-photo-viewer").boundingBox();
    assert.ok(bounds.y + bounds.height + 4 <= modal.y + modal.height, "The ring must fit even around a 1px photo");
    await mkdir(screenshots, { recursive: true });
    await page.screenshot({ path: resolve(screenshots, "inbox-photo-close-focus-390.png") });
    await page.keyboard.press("Enter");
    assert.equal(await close.isVisible(), false);
    assert.equal(await photo.evaluate((node) => node === document.activeElement), true);
  });
});
