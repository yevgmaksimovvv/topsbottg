import { disableAdminControls } from "./admins.js";
import { isUnconfirmedWrite } from "./api.js";
import { SEARCH_DEBOUNCE_MS } from "./constants.js";
import { setToast, state } from "./store.js";
import { telegramWebApp } from "./telegram.js";
import { escapeHtml } from "./utils.js";
import {
  backFromCampaignReview, bindCampaignControls, campaignsActive, leaveCampaignScreens,
  openCampaignCompose, openCampaignHistory, refreshCampaignsFromEvent,
} from "./campaigns.js";

const inbox = {
  client: null,
  actorId: null,
  conversations: [],
  nextCursor: null,
  listRequest: 0,
  listLoading: false,
  listError: "",
  listController: null,
  listDepth: 1,
  listRetry: null,
  listAnchor: null,
  listRefreshTimer: null,
  listRefreshPending: false,
  summaryController: null,
  summaryRequest: 0,
  historyController: null,
  openController: null,
  openRequest: 0,
  readController: null,
  query: "",
  group: "",
  newQuery: "",
  newGroup: "",
  newUsers: [],
  newOffset: 0,
  newHasMore: false,
  newLoading: false,
  newError: "",
  newRequest: 0,
  newController: null,
  newSearchTimer: null,
  current: null,
  messages: [],
  historyCursor: null,
  historyRequest: 0,
  historyLoading: false,
  historyError: "",
  readThrough: 0,
  firstUnread: null,
  historyNewestId: null,
  historyOldestId: null,
  seenIncoming: new Set(),
  authorLabels: new Map(),
  replyTo: null,
  unread: 0,
  searchTimer: null,
  opener: null,
  backHandler: null,
  sendScope: 0,
  sending: new Map(),
  pendingSends: new Map(),
  replacedRetries: new Set(),
  sentFiles: new Map(),
  retryReview: null,
  sendFeedbackOwners: new Map(),
  draftEdit: 0,
  openingUser: false,
  draftFile: null,
  draftPending: null,
  mediaUrls: new Map(),
  mediaSizes: new Map(),
  mediaRequests: new Map(),
  mediaErrors: new Map(),
  oversizedMedia: new Set(),
  documentDownloads: new Map(),
  lastDocumentDownloadId: null,
  mediaObserver: null,
  viewerPendingId: null,
};
let bound = false;

const el = (id) => document.getElementById(id);
const dialog = () => el("inbox-dialog");
const isOpen = () => Boolean(dialog()?.open);
const text = (value) => escapeHtml(String(value ?? ""));
const time = (value) => {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? ""
    : new Intl.DateTimeFormat("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }).format(date);
};
const label = (user) => user?.full_name || "Пользователь";
const statusText = {
  queued: "В очереди",
  sending: "Отправляется",
  sent: "Отправлено",
  failed: "Ошибка отправки",
  unconfirmed: "Результат неизвестен",
};
const key = () => window.crypto?.randomUUID?.() || String(Date.now()) + "-" + Math.random().toString(36).slice(2);
// A fixed window batches a live burst without waiting for the stream to go quiet.
const LIST_REFRESH_MS = 100;
const CONVERSATION_PAGE_SIZE = 50;
const MAX_ATTACHMENT_BYTES = 20_000_000;
const MAX_PHOTO_BYTES = 10 * 1024 * 1024;
const MAX_MEDIA_CACHE_BYTES = 32 * 1024 * 1024;
const MAX_MEDIA_CACHE_ITEMS = 8;
const PHOTO_TYPES = new Set(["image/jpeg", "image/png"]);
const FILE_TYPES = new Set([
  "application/pdf", "application/zip", "text/plain",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  ...PHOTO_TYPES, "audio/ogg",
]);
const bytesFormat = new Intl.NumberFormat("ru-RU");
function fileSize(size, kind, limit = MAX_ATTACHMENT_BYTES) {
  if (size == null) return "";
  if (size > limit) return bytesFormat.format(size) + " Б";
  const photo = kind === "photo";
  const base = photo ? 1024 : 1000;
  if (size < base) return size + " Б";
  if (size < base * base) return (size / base).toFixed(1) + (photo ? " КиБ" : " КБ");
  return (size / (base * base)).toFixed(1) + (photo ? " МиБ" : " МБ");
}
const fileKind = (file) => PHOTO_TYPES.has(file.type) ? "photo" :
  file.type === "audio/ogg" ? "voice" : "document";

function touchMedia(id) {
  const url = inbox.mediaUrls.get(id);
  if (!url) return;
  inbox.mediaUrls.delete(id);
  inbox.mediaUrls.set(id, url);
}

function mediaNearViewport(id) {
  const history = el("inbox-history");
  const message = el("inbox-messages")?.querySelector('[data-inbox-message="' + id + '"]');
  if (!history || !message || el("inbox-history-screen")?.hidden) return false;
  const viewport = history.getBoundingClientRect();
  const box = message.getBoundingClientRect();
  return box.bottom >= viewport.top && box.top <= viewport.bottom;
}

function mediaPinned(id) {
  const viewer = el("inbox-photo-viewer");
  if ((viewer?.open && Number(viewer.dataset.mediaId) === id) ||
      inbox.viewerPendingId === id) return true;
  const audio = el("inbox-messages")?.querySelector('[data-inbox-audio-player="' + id + '"]');
  return Boolean(audio && (document.activeElement === audio || (!audio.paused && !audio.ended))) ||
    mediaNearViewport(id);
}

function trimMediaCache() {
  let bytes = [...inbox.mediaSizes.values()].reduce((sum, size) => sum + size, 0);
  let changed = false;
  for (const [id, url] of inbox.mediaUrls) {
    if (bytes <= MAX_MEDIA_CACHE_BYTES && inbox.mediaUrls.size <= MAX_MEDIA_CACHE_ITEMS) break;
    if (mediaPinned(id)) continue;
    URL.revokeObjectURL(url);
    inbox.mediaUrls.delete(id);
    bytes -= inbox.mediaSizes.get(id) || 0;
    inbox.mediaSizes.delete(id);
    for (const photo of el("inbox-messages")?.querySelectorAll('[data-inbox-photo="' + id + '"]') || [])
      photo.removeAttribute("src");
    const audio = el("inbox-messages")?.querySelector('[data-inbox-audio-player="' + id + '"]');
    if (audio) {
      const attachment = audio.closest(".inbox-attachment");
      const message = inbox.messages.find((item) => Number(item.id) === id);
      if (attachment && message) attachment.outerHTML = mediaMarkup(message);
    }
    changed = true;
  }
  if (changed) syncMedia();
}

function clearDocumentDownloads() {
  for (const download of inbox.documentDownloads.values()) {
    download.controller?.abort();
    clearTimeout(download.timer);
    download.ticket = null;
  }
  inbox.documentDownloads.clear();
  inbox.lastDocumentDownloadId = null;
}

function clearMedia() {
  clearDocumentDownloads();
  inbox.mediaObserver?.disconnect();
  inbox.mediaObserver = null;
  for (const controller of inbox.mediaRequests.values()) controller.abort();
  inbox.mediaRequests.clear();
  for (const url of inbox.mediaUrls.values()) URL.revokeObjectURL(url);
  inbox.mediaUrls.clear();
  inbox.mediaSizes.clear();
  inbox.mediaErrors.clear();
  inbox.oversizedMedia.clear();
  inbox.viewerPendingId = null;
  const viewer = el("inbox-photo-viewer");
  if (viewer?.open) viewer.close();
  if (viewer) delete viewer.dataset.mediaId;
  const image = el("inbox-photo-full");
  if (image) image.removeAttribute("src");
}

export function isInboxEnabled() {
  return Boolean(inbox.client);
}

function status(nodeId, message) {
  const node = el(nodeId);
  if (node) node.textContent = message || "";
}

function isAbort(error) {
  return error?.name === "AbortError";
}

function handleRequestError(error) {
  if (error?.status === 401 || error?.status === 403) {
    disableInboxAccess();
    return true;
  }
  return false;
}

function cancelRequests() {
  clearMedia();
  for (const prop of ["listController", "summaryController", "historyController", "openController", "readController", "newController"]) {
    inbox[prop]?.abort();
    inbox[prop] = null;
  }
}

export function disableInboxAccess() {
  if (!inbox.client) return;
  configureInboxClient(null);
  disableAdminControls();
  setToast("Доступ к переписке прекращён. Откройте Mini App заново после проверки прав.", "warning");
}

function paintBadge() {
  const badge = el("inbox-unread");
  if (!badge) return;
  badge.textContent = inbox.unread > 99 ? "99+" : String(inbox.unread);
  badge.classList.toggle("hidden", !inbox.unread);
}

async function loadSummary() {
  if (!inbox.client) return;
  const requestId = ++inbox.summaryRequest;
  inbox.summaryController?.abort();
  const controller = new AbortController();
  inbox.summaryController = controller;
  const client = inbox.client;
  try {
    const response = await client.summary({ signal: controller.signal });
    if (requestId !== inbox.summaryRequest || client !== inbox.client || controller.signal.aborted) return;
    inbox.unread = Math.max(0, Number(response?.unread_count) || 0);
    paintBadge();
  } catch (error) {
    if (!isAbort(error) && requestId === inbox.summaryRequest) handleRequestError(error);
  } finally {
    if (inbox.summaryController === controller) inbox.summaryController = null;
  }
}

function renderGroups() {
  for (const [id, selected] of [["inbox-group", inbox.group], ["inbox-new-group", inbox.newGroup]]) {
    const control = el(id);
    if (!control) continue;
    control.replaceChildren(new Option("Все группы", ""));
    for (const group of state.studyGroups) control.add(new Option(group.code, String(group.id)));
    control.value = selected;
    if (control.selectedIndex === -1) {
      control.add(new Option("Выбранная группа", selected));
      control.value = selected;
    }
  }
}

function renderConversations() {
  const list = el("inbox-conversations");
  if (!list) return;
  const focusedId = document.activeElement?.dataset.inboxConversation;
  const anchor = rememberListPosition();
  list.innerHTML = inbox.conversations.map((item) => {
    const user = item.user || {};
    const last = item.last_message;
    const snippet = typeof last === "string" ? last
      : last?.text || last?.caption || (last?.kind ? "Вложение" : "Сообщений пока нет");
    const unread = Math.max(0, Number(item.unread_count) || 0);
    return '<button type="button" class="inbox-conversation" data-inbox-conversation="' + Number(item.id) + '">' +
      '<span class="inbox-row-heading"><strong>' + text(label(user)) + '</strong>' +
      '<time>' + text(time(item.last_message_at)) + '</time></span>' +
      (user.study_group_name ? '<span class="inbox-row-subtitle">' + text(user.study_group_name) + '</span>' : "") +
      '<span class="inbox-row-bottom"><span class="inbox-snippet">' + text(snippet) + '</span>' +
      (unread ? '<span class="inbox-count" aria-label="Непрочитанных: ' + unread + '">' + (unread > 99 ? "99+" : unread) + '</span>' : "") +
      '</span></button>';
  }).join("");
  restoreListPosition(anchor);
  if (focusedId) {
    const row = list.querySelector('[data-inbox-conversation="' + focusedId + '"]');
    const viewport = list.getBoundingClientRect();
    const bounds = row?.getBoundingClientRect();
    // Transfer to the list itself when retaining focus would leave Enter acting on a hidden row.
    const target = bounds && bounds.bottom > viewport.top && bounds.top < viewport.bottom ? row : list;
    target.focus({ preventScroll: true });
  }
}

function rememberListPosition() {
  const list = el("inbox-conversations");
  if (el("inbox-list-screen").hidden) return inbox.listAnchor;
  const top = list.getBoundingClientRect().top;
  const row = list.scrollTop > 0
    ? [...list.children].find((item) => item.getBoundingClientRect().bottom > top)
    : null;
  inbox.listAnchor = {
    id: row?.dataset.inboxConversation,
    offset: row ? row.getBoundingClientRect().top - top : 0,
    scrollTop: list.scrollTop,
  };
  return inbox.listAnchor;
}

function restoreListPosition(anchor) {
  if (!anchor || el("inbox-list-screen").hidden) return;
  const list = el("inbox-conversations");
  const row = list.querySelector('[data-inbox-conversation="' + anchor.id + '"]');
  list.scrollTop = row
    ? list.scrollTop + row.getBoundingClientRect().top - list.getBoundingClientRect().top - anchor.offset
    : anchor.scrollTop;
}

function paintListStatus() {
  const more = el("inbox-more");
  more?.classList.toggle("hidden", !inbox.nextCursor);
  if (more) more.disabled = inbox.listLoading;
  el("inbox-list-retry")?.classList.toggle("hidden", !inbox.listError);
  status("inbox-list-status", inbox.listLoading
    ? (inbox.conversations.length ? "" : "Загружаем диалоги…")
    : inbox.listError || (inbox.conversations.length ? "" : "Диалогов пока нет."));
}

function clearListRefresh() {
  clearTimeout(inbox.listRefreshTimer);
  inbox.listRefreshTimer = null;
  inbox.listRefreshPending = false;
}

function scheduleListRefresh() {
  inbox.listRefreshPending = true;
  if (inbox.listLoading || inbox.listRefreshTimer !== null) return;
  inbox.listRefreshTimer = window.setTimeout(() => {
    inbox.listRefreshTimer = null;
    if (inbox.listRefreshPending && (!el("inbox-list-screen")?.hidden || inbox.current)) {
      void loadConversations();
    }
  }, LIST_REFRESH_MS);
}

function cancelListRequest() {
  ++inbox.listRequest;
  inbox.listController?.abort();
  inbox.listController = null;
  inbox.listLoading = false;
  clearTimeout(inbox.searchTimer);
  clearListRefresh();
}

function resetList({ debounce = false } = {}) {
  cancelListRequest();
  inbox.conversations = [];
  inbox.nextCursor = null;
  inbox.listDepth = 1;
  inbox.listError = "";
  inbox.listRetry = null;
  inbox.listAnchor = null;
  el("inbox-conversations").replaceChildren();
  if (debounce) {
    inbox.listLoading = true;
    paintListStatus();
    inbox.searchTimer = window.setTimeout(() => {
      inbox.listLoading = false;
      void loadConversations();
    }, SEARCH_DEBOUNCE_MS);
  } else {
    void loadConversations();
  }
}

async function loadConversations(mode = "refresh", depth = inbox.listDepth + Number(mode === "more")) {
  if (!inbox.client || !isOpen() || inbox.listLoading || (mode === "more" && !inbox.nextCursor)) return;
  const generation = ++inbox.listRequest;
  const client = inbox.client;
  const controller = new AbortController();
  inbox.listController = controller;
  const options = { query: inbox.query, study_group_id: inbox.group, limit: CONVERSATION_PAGE_SIZE,
    signal: controller.signal };
  const isCurrent = () => generation === inbox.listRequest && client === inbox.client &&
    !controller.signal.aborted && isOpen();

  if (mode === "refresh") clearListRefresh();
  inbox.listLoading = true;
  inbox.listError = "";
  paintListStatus();
  try {
    const append = mode === "more";
    let restarted = false;
    let cursor = append ? inbox.nextCursor : null;
    let pagesLeft = append ? 1 : depth;
    let byId = new Map((append ? inbox.conversations : []).map((item) => [item.id, item]));
    do {
      try {
        const response = await client.conversations({ ...options, cursor });
        if (!isCurrent()) return;
        for (const item of response.items || []) byId.set(item.id, item);
        cursor = response.next_cursor ?? null;
        pagesLeft = cursor ? pagesLeft - 1 : 0;
      } catch (error) {
        if (!isCurrent() || restarted || !cursor ||
            !error?.invalidCursor) throw error;
        // An expired cursor cannot be combined with rows from a new snapshot.
        restarted = true;
        mode = "refresh";
        cursor = null;
        pagesLeft = depth;
        byId = new Map();
      }
    } while (pagesLeft > 0);
    inbox.conversations = [...byId.values()];
    inbox.nextCursor = cursor;
    inbox.listDepth = depth;
    renderConversations();
  } catch (error) {
    if (isCurrent() && !isAbort(error) && !handleRequestError(error)) {
      inbox.listError = error?.message || "Не удалось загрузить диалоги.";
      inbox.listRetry = { mode, depth };
    }
  } finally {
    if (isCurrent()) {
      inbox.listController = null;
      inbox.listLoading = false;
      paintListStatus();
      if (inbox.listRefreshPending) scheduleListRefresh();
    }
  }
}

function renderNewUsers() {
  const list = el("inbox-new-users");
  if (!list) return;
  list.innerHTML = inbox.newUsers.map((user) =>
    '<button type="button" class="inbox-new-user" data-inbox-new-user="' + Number(user.id) + '">' +
    '<span class="inbox-row-heading"><strong>' + text(user.full_name) + '</strong></span>' +
    (user.study_group?.code ? '<span class="inbox-row-subtitle">' + text(user.study_group.code) + '</span>' : "") +
    '</button>'
  ).join("");
  el("inbox-new-more")?.classList.toggle("hidden", !inbox.newHasMore);
  if (el("inbox-new-more")) el("inbox-new-more").disabled = inbox.newLoading;
  el("inbox-new-retry")?.classList.toggle("hidden", !inbox.newError);
  status("inbox-new-status", inbox.newLoading
    ? "Ищем пользователей…"
    : inbox.newError || (inbox.newUsers.length ? "" : "Пользователи не найдены."));
}

async function loadNewUsers(reset = false) {
  if (!inbox.client || (inbox.newLoading && !reset) || !isOpen()) return;
  const generation = ++inbox.newRequest;
  inbox.newController?.abort();
  const controller = new AbortController();
  inbox.newController = controller;
  const client = inbox.client;
  const query = inbox.newQuery;
  const group = inbox.newGroup;
  if (reset) {
    inbox.newUsers = [];
    inbox.newOffset = 0;
    inbox.newHasMore = false;
  }
  inbox.newLoading = true;
  inbox.newError = "";
  renderNewUsers();
  try {
    const page = await client.users({
      search: query, study_group_id: group, offset: inbox.newOffset, limit: 50,
      signal: controller.signal,
    });
    if (generation !== inbox.newRequest || controller.signal.aborted ||
        client !== inbox.client || el("inbox-new-screen")?.hidden || !isOpen()) return;
    const seen = new Set(inbox.newUsers.map((user) => Number(user.id)));
    for (const user of page.items || []) {
      if (!seen.has(Number(user.id))) inbox.newUsers.push(user);
    }
    inbox.newOffset = Number(page.offset || 0) + (page.items || []).length;
    inbox.newHasMore = Boolean(page.has_more);
  } catch (error) {
    if (generation === inbox.newRequest && !isAbort(error) && client === inbox.client) {
      if (!handleRequestError(error)) inbox.newError = error?.message || "Не удалось найти пользователей.";
    }
  } finally {
    if (inbox.newController === controller) inbox.newController = null;
    if (generation === inbox.newRequest && client === inbox.client) {
      inbox.newLoading = false;
      renderNewUsers();
    }
  }
}

function showNewDialog() {
  rememberListPosition();
  cancelListRequest();
  inbox.newQuery = "";
  inbox.newGroup = "";
  inbox.newUsers = [];
  inbox.newOffset = 0;
  inbox.newHasMore = false;
  el("inbox-list-screen").hidden = true;
  el("inbox-history-screen").hidden = true;
  el("inbox-new-screen").hidden = false;
  el("inbox-new").hidden = true;
  el("inbox-back").hidden = false;
  el("inbox-back").setAttribute("aria-label", "Назад к диалогам");
  el("inbox-title").textContent = "Выбор собеседника";
  el("inbox-new-search").value = "";
  renderGroups();
  void loadNewUsers(true);
  el("inbox-new-search").focus();
}

function showList({ reset = false } = {}) {
  leaveCampaignScreens();
  clearDocumentDownloads();
  ++inbox.historyRequest;
  ++inbox.newRequest;
  ++inbox.openRequest;
  inbox.openController?.abort();
  inbox.openingUser = false;
  inbox.newController?.abort();
  clearTimeout(inbox.newSearchTimer);
  inbox.historyController?.abort();
  inbox.readController?.abort();
  leaveHistory();
  inbox.current = null;
  inbox.messages = [];
  inbox.seenIncoming.clear();
  inbox.replyTo = null;
  const anchor = inbox.listAnchor;
  el("inbox-list-screen").hidden = false;
  restoreListPosition(anchor);
  el("inbox-history-screen").hidden = true;
  el("inbox-new-screen").hidden = true;
  el("inbox-new").hidden = false;
  el("inbox-back").hidden = true;
  el("inbox-title").textContent = "Сообщения";
  el("inbox-search")?.focus();
  if (reset) resetList();
  else if (inbox.listLoading) scheduleListRefresh();
  else void loadConversations();
  void loadSummary();
}

function renderReply() {
  const node = el("inbox-reply");
  if (!node) return;
  node.replaceChildren();
  if (inbox.replyTo == null) return;
  const message = inbox.messages.find((item) => item.id === inbox.replyTo);
  const line = document.createElement("span");
  line.textContent = "Ответ на: " + (message?.text || message?.caption || "сообщение").slice(0, 90);
  const button = document.createElement("button");
  button.type = "button";
  button.id = "inbox-clear-reply";
  button.textContent = "×";
  button.setAttribute("aria-label", "Отменить ответ");
  node.append(line, button);
}

function messageClock(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? ""
    : new Intl.DateTimeFormat("ru-RU", { hour: "2-digit", minute: "2-digit" }).format(date);
}

function attachmentTooLarge(id, attachment) {
  return inbox.oversizedMedia.has(id) || attachment?.size > MAX_ATTACHMENT_BYTES;
}

function mediaMarkup(message) {
  const attachment = message.attachment;
  if (!attachment) return "";
  const id = Number(message.id);
  const kind = attachment.kind || message.kind;
  const name = attachment.filename || (kind === "voice" ? "Голосовое сообщение" :
    kind === "photo" ? "Фотография" : "Документ");
  const size = fileSize(attachment.size, kind);
  const meta = size ? " · " + size : "";
  const tooLarge = attachmentTooLarge(id, attachment);
  const unavailable = tooLarge || !attachment.available || !Number.isSafeInteger(id) || id <= 0;
  const error = unavailable ? null : inbox.mediaErrors.get(id);
  const download = unavailable ? null : inbox.documentDownloads.get(id);
  let content;
  if (kind === "photo" && !unavailable) {
    content = '<button type="button" class="inbox-photo-button" data-inbox-view-photo="' + id +
      '" aria-label="Открыть фотографию">' +
      '<img data-inbox-photo="' + id + '" alt="Фотография" />' +
      '<span class="inbox-photo-placeholder">Фотография' + text(meta) + '</span></button>';
  } else if (kind === "voice" && !unavailable) {
    const cached = inbox.mediaUrls.get(id);
    content = cached
      ? '<audio controls preload="metadata" data-inbox-audio-player="' + id +
        '" src="' + text(cached) + '" aria-label="Голосовое сообщение"></audio>'
      : '<button type="button" class="inbox-media-link" data-inbox-load-voice="' + id +
        '">▶ Голосовое сообщение' + text(attachment.duration ? " · " + attachment.duration + " с" : "") +
        text(meta) + '</button>';
  } else if (!unavailable) {
    const action = download?.ticket ? "Открыть в браузере · " : "↓ ";
    content = '<button type="button" class="inbox-media-link" data-inbox-download="' + id + '"' +
      (download?.controller || download?.cooldown ? ' aria-disabled="true"' : "") +
      (download?.controller ? ' aria-busy="true"' : "") + '>' +
      action + text(name) + text(meta) + '</button>';
  } else {
    content = '<span class="inbox-media-unavailable">' + text(name) + text(meta) +
      (inbox.oversizedMedia.has(id)
        ? ' · <span role="status">Файл превышает допустимый размер.</span>'
        : tooLarge ? " · Недоступно по размеру"
          : message.delivery_status === "queued" || message.delivery_status === "sending"
            ? " · Ожидает отправки" : " · Недоступно") + '</span>';
  }
  return '<div class="inbox-attachment">' + content +
    (error ? '<div class="inbox-media-error" role="status">' + text(error) +
      (download?.ticket ? "" :
        '<button type="button" data-inbox-reload-media="' + id + '">Повторить</button>') + '</div>' : "") +
    (download?.controller ?
      '<div class="inbox-document-status" role="status">Готовим ссылку…</div>' :
      inbox.lastDocumentDownloadId === id && download?.opened ?
        '<div class="inbox-document-status" role="status">Не открылось? Нажмите ещё раз.</div>' : "") + '</div>';
}

function syncMedia() {
  inbox.mediaObserver?.disconnect();
  inbox.mediaObserver = null;
  const photos = [...(el("inbox-messages")?.querySelectorAll("[data-inbox-photo]") || [])];
  const pending = [];
  for (const photo of photos) {
    const id = Number(photo.dataset.inboxPhoto);
    const url = inbox.mediaUrls.get(id);
    if (url) {
      if (photo.getAttribute("src") !== url) photo.src = url;
      if (mediaNearViewport(id)) touchMedia(id);
    } else if (!inbox.mediaErrors.has(id) && !inbox.mediaRequests.has(id)) {
      pending.push(photo);
    }
  }
  if (pending.length && typeof IntersectionObserver !== "undefined") {
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        observer.unobserve(entry.target);
        const id = Number(entry.target.dataset.inboxPhoto);
        const message = inbox.messages.find((item) => Number(item.id) === id);
        if (message) void loadMedia(message);
      }
    }, { root: el("inbox-history"), rootMargin: "0px" });
    inbox.mediaObserver = observer;
    for (const photo of pending) observer.observe(photo);
  }
}

async function downloadDocument(message, focusFrom) {
  const webApp = telegramWebApp();
  if (typeof webApp?.openLink !== "function") return loadMedia(message, { download: true });
  const id = Number(message.id);
  const client = inbox.client;
  const conversationId = inbox.current?.id;
  if (!Number.isSafeInteger(id) || id <= 0 || !message.attachment?.available || attachmentTooLarge(id, message.attachment) ||
      !client || !isOpen() || conversationId !== message.conversation_id) return;
  const update = () => {
    const active = document.activeElement;
    if (active?.dataset.inboxDownload === String(id)) focusFrom = active;
    renderHistory({ preserveScroll: true, focusFrom });
  };
  const pending = inbox.documentDownloads.get(id);
  if (pending?.controller || pending?.cooldown) return;
  inbox.lastDocumentDownloadId = id;
  if (pending?.ticket) {
    openDocumentInBrowser(id, pending, webApp, update);
    return;
  }

  const clickedAt = performance.now();
  const controller = new AbortController();
  const expiresAt = Date.now() + 60_000;
  const download = { controller, ticket: null, expiresAt, timer: null };
  inbox.documentDownloads.set(id, download);
  inbox.mediaErrors.delete(id);
  update();
  const isCurrent = () => inbox.documentDownloads.get(id) === download &&
    inbox.client === client && inbox.current?.id === conversationId && isOpen();
  try {
    const { ticket, expires_in } = await client.documentDownloadTicket(id, { signal: controller.signal }) || {};
    if (!isCurrent()) return;
    if (typeof ticket !== "string" || ticket.length !== 43 || !/^[A-Za-z0-9_-]+$/.test(ticket) || expires_in !== 60) {
      throw new Error("Сервер не выдал ссылку на документ.");
    }
    download.controller = null;
    download.ticket = ticket;
    download.timer = window.setTimeout(() => expireDocumentDownload(id, download, update), expiresAt - Date.now());
    // Telegram accepts one handoff per gesture and ignores gestures older than one second.
    if (inbox.lastDocumentDownloadId === id && navigator.userActivation?.isActive &&
        performance.now() - clickedAt < 900) {
      openDocumentInBrowser(id, download, webApp, update);
    } else {
      update();
    }
  } catch (error) {
    if (!isCurrent() || isAbort(error) || handleRequestError(error)) return;
    inbox.documentDownloads.delete(id);
    if (error?.status === 413) inbox.oversizedMedia.add(id);
    else inbox.mediaErrors.set(id, error?.status === 404 ? "Файл больше недоступен." :
      "Не удалось получить ссылку на документ.");
    update();
  }
}

function expireDocumentDownload(id, download, update) {
  clearTimeout(download.timer);
  download.ticket = null;
  inbox.documentDownloads.delete(id);
  inbox.mediaErrors.set(id, "Срок ссылки истёк. Запросите новую ссылку.");
  update();
}

function openDocumentInBrowser(id, download, webApp, update) {
  if (Date.now() >= download.expiresAt) {
    expireDocumentDownload(id, download, update);
    return;
  }
  const url = new URL("../download.html", import.meta.url);
  try {
    if (url.origin !== location.origin) throw new Error();
    url.hash = download.ticket;
    if (webApp.openLink(url.href) === false) throw new Error();
  } catch {
    // The native client can reject a handoff after the original gesture has ended.
    inbox.mediaErrors.set(id, "Не удалось открыть браузер. Нажмите «Открыть в браузере».");
    update();
    return;
  }
  download.ticket = null;
  download.opened = download.cooldown = true;
  clearTimeout(download.timer);
  inbox.mediaErrors.delete(id);
  // A fast response can arrive between clicks of a double click.
  download.timer = window.setTimeout(() => {
    download.cooldown = false;
    update();
  }, 1000);
  update();
}

async function loadMedia(message, { download = false, focusFrom = null } = {}) {
  const id = Number(message.id);
  if (!Number.isSafeInteger(id) || id <= 0 || !message.attachment?.available || attachmentTooLarge(id, message.attachment) ||
      !inbox.client || inbox.mediaRequests.has(id)) return;
  if (!download && inbox.mediaUrls.has(id)) {
    touchMedia(id);
    return inbox.mediaUrls.get(id);
  }
  const conversationId = inbox.current?.id;
  const client = inbox.client;
  const controller = new AbortController();
  inbox.mediaRequests.set(id, controller);
  // Keep the voice retry button in place if history updates during the request.
  if (message.kind !== "voice") inbox.mediaErrors.delete(id);
  try {
    const blob = await client.download(id, { signal: controller.signal });
    if (controller.signal.aborted || client !== inbox.client ||
        inbox.current?.id !== conversationId || !isOpen()) return;
    if (!(blob instanceof Blob)) throw new Error("Файл недоступен.");
    const url = URL.createObjectURL(blob);
    if (download) {
      const link = document.createElement("a");
      link.href = url;
      link.download = (message.attachment.filename || (message.kind === "photo" ? "photo.jpg" :
        message.kind === "voice" ? "voice.ogg" : "document")).replaceAll("\\", "/").split("/").at(-1);
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1500);
    } else {
      inbox.mediaUrls.set(id, url);
      inbox.mediaSizes.set(id, blob.size);
    }
    inbox.mediaErrors.delete(id);
    renderHistory({ preserveScroll: true, focusFrom });
    trimMediaCache();
    return url;
  } catch (error) {
    if (controller.signal.aborted || isAbort(error)) return;
    if (handleRequestError(error)) return;
    if (inbox.current?.id !== conversationId || client !== inbox.client) return;
    if (error?.status === 413) inbox.oversizedMedia.add(id);
    else inbox.mediaErrors.set(id, error?.status === 415 ? "Формат файла не поддерживается." :
      error?.status === 404 ? "Файл больше недоступен." :
        error?.message || "Не удалось загрузить файл.");
    renderHistory({ preserveScroll: true, focusFrom });
  } finally {
    if (inbox.mediaRequests.get(id) === controller) inbox.mediaRequests.delete(id);
  }
}

function renderFilePreview() {
  const preview = el("inbox-file-preview");
  if (!preview) return;
  if (!inbox.draftFile) {
    preview.hidden = true;
    preview.replaceChildren();
    status("inbox-file-status", "");
    return;
  }
  const { file, kind } = inbox.draftFile;
  const name = document.createElement("span");
  name.textContent = (kind === "photo" ? "Фото: " : kind === "voice" ? "Голосовое: " : "Файл: ") +
    file.name + " · " + fileSize(file.size, kind, maxUploadBytes(kind));
  const remove = document.createElement("button");
  remove.type = "button";
  remove.textContent = "×";
  remove.setAttribute("aria-label", "Убрать вложение");
  remove.id = "inbox-remove-file";
  preview.replaceChildren(name, remove);
  preview.hidden = false;
}

function reconcileHistory(list, markup, focusFrom, retryFocus) {
  const next = document.createElement("div");
  next.innerHTML = markup;
  const oldById = new Map([...list.querySelectorAll(":scope > [data-inbox-message]")].map(
    (node) => [node.dataset.inboxMessage, node]));
  const prepared = [];
  const active = document.activeElement;
  let focusTo = null;
  for (const proposed of [...next.children]) {
    const previous = proposed.dataset.inboxMessage
      ? oldById.get(proposed.dataset.inboxMessage) : null;
    const oldMedia = previous?.querySelector(":scope > .inbox-attachment");
    const newMedia = proposed.querySelector(":scope > .inbox-attachment");
    const oldAudio = oldMedia?.querySelector("[data-inbox-audio-player]");
    const newAudio = newMedia?.querySelector("[data-inbox-audio-player]");
    const keepAudio = oldAudio && newAudio && oldAudio.getAttribute("src") === newAudio.getAttribute("src");
    const keepVoiceButton = oldMedia?.contains(active) && previous.classList.contains("has-voice") &&
      inbox.mediaRequests.has(Number(previous.dataset.inboxMessage)) &&
      oldMedia.outerHTML === newMedia?.outerHTML;
    let node = proposed;
    if (keepAudio || keepVoiceButton) {
      for (const child of [...previous.children]) {
        if (child !== oldMedia) child.remove();
      }
      let afterMedia = false;
      for (const child of [...proposed.children]) {
        if (child === newMedia) {
          afterMedia = true;
        } else if (afterMedia) {
          previous.append(child);
        } else {
          previous.insertBefore(child, oldMedia);
        }
      }
      previous.className = proposed.className;
      node = previous;
    } else if (previous) {
      const comparable = previous.cloneNode(true);
      for (const img of comparable.querySelectorAll("[data-inbox-photo]")) img.removeAttribute("src");
      if (comparable.outerHTML === proposed.outerHTML) node = previous;
    }
    if (node !== previous && previous) {
      if (active === previous || (previous.contains(active) && active.hasAttribute("data-inbox-retry")) ||
          (oldMedia?.contains(active) && newMedia?.querySelector(".inbox-media-unavailable"))) {
        focusFrom = active;
        focusTo = proposed;
      } else if (oldMedia?.contains(active) && active.hasAttribute("data-inbox-download")) {
        focusFrom = active;
        focusTo = proposed.querySelector("[data-inbox-download]");
      } else if (focusFrom && previous.contains(focusFrom)) {
        focusTo = proposed.querySelector("[data-inbox-download]") ||
          newAudio || proposed.querySelector("[data-inbox-reload-media]");
      }
    }
    prepared.push(node);
  }
  if (retryFocus?.from === active) {
    focusFrom = active;
    focusTo = prepared.find((node) => node.dataset.inboxMessage === String(retryFocus.to)) ??
      el("inbox-history");
  }
  const retained = new Set(prepared.filter((node) => node.parentElement === list));
  const transferFocus = focusTo && document.activeElement === focusFrom;
  for (const existing of [...list.children]) {
    if (!retained.has(existing)) existing.remove();
  }
  prepared.forEach((node, index) => {
    if (list.children[index] !== node) list.insertBefore(node, list.children[index] || null);
  });
  if (transferFocus) focusTo.focus({ preventScroll: true });
  return transferFocus && retryFocus?.from === active ? focusTo : null;
}

function revealHistoryFocus(history, target) {
  if (target === history) return;
  const view = history.getBoundingClientRect();
  const row = target.getBoundingClientRect();
  const style = getComputedStyle(history);
  const top = view.top + (parseFloat(style.scrollPaddingTop) || 0);
  const bottom = view.bottom - (parseFloat(style.scrollPaddingBottom) || 0);
  if (row.top < top || row.height > bottom - top) history.scrollTop += row.top - top;
  else if (row.bottom > bottom) history.scrollTop += row.bottom - bottom;
}

function pendingInHistory() {
  return [...inbox.pendingSends.values()].filter((row) =>
    row.conversation_id === inbox.current?.id && row._hiddenScope !== inbox.sendScope);
}

function renderHistory({ preserveScroll = false, focusFrom = null, retryFocus = null } = {}) {
  const scroll = el("inbox-history");
  const list = el("inbox-messages");
  if (!scroll || !list) return;
  const oldHeight = scroll.scrollHeight;
  const oldTop = scroll.scrollTop;
  const atBottom = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 75;
  const unreadStart = unreadIncoming()[0]?.id;
  for (const message of inbox.messages) {
    if (message.direction !== "outgoing" || message.author_admin_telegram_id == null) continue;
    const id = String(message.author_admin_telegram_id);
    if (!inbox.authorLabels.has(id)) {
      inbox.authorLabels.set(id, "Администратор " + (inbox.authorLabels.size + 1));
    }
  }
  const multipleAuthors = inbox.authorLabels.size > 1;
  const rows = [...inbox.messages, ...pendingInHistory()];
  const markup = rows.map((message, index) => {
    const outgoing = message.direction === "outgoing";
    const delivery = outgoing && message.delivery_status ? message.delivery_status : null;
    const retryWarningId = delivery === "failed" && message.delivery_outcome_uncertain
      ? "inbox-retry-warning-" + text(message.id) : null;
    const body = message.text || message.caption || "";
    const isUnread = unreadStart === message.id;
    const authorId = message.author_admin_telegram_id;
    const previous = rows[index - 1];
    const showAuthor = outgoing && multipleAuthors && authorId != null &&
      (!previous || previous.direction !== "outgoing" || previous.author_admin_telegram_id !== authorId);
    const replyId = message.reply_to_message_id ?? message._sendRequest?.reply_to_message_id;
    const quoted = replyId != null
      ? inbox.messages.find((item) => Number(item.id) === Number(replyId))
      : message.reply_to_telegram_message_id == null ? null
        : inbox.messages.find((item) => Number(item.telegram_message_id) === Number(message.reply_to_telegram_message_id));
    const hasReply = replyId != null || message.reply_to_telegram_message_id != null ||
      message.delivery_error_code === "reply_unavailable";
    const quoteText = quoted?.text || quoted?.caption ||
      (quoted?.attachment ? "Вложение" : "Ответ на сообщение");
    const quote = !hasReply ? "" : quoted
      ? '<button type="button" class="inbox-message-reply" data-inbox-jump="' +
        text(quoted.id) + '">' + text(quoteText.slice(0, 110)) + '</button>'
      : '<span class="inbox-message-reply">' + text(quoteText) + '</span>';
    return (isUnread ? '<div class="inbox-unread-divider">Непрочитанные сообщения</div>' : "") +
      '<article class="inbox-message ' + (outgoing ? "is-outgoing" : "is-incoming") +
      (message.kind === "photo" && message.attachment?.available ? " has-photo" : "") +
      (message.kind === "voice" && message.attachment?.available ? " has-voice" : "") +
      (["failed", "unconfirmed"].includes(delivery) ? ' has-failure' : "") + '" data-inbox-message="' + text(message.id) +
      '" tabindex="0">' +
      (showAuthor ? '<span class="inbox-message-author" title="Telegram ID: ' + text(authorId) +
        '">' + text(inbox.authorLabels.get(String(authorId))) + '</span>' : "") +
      quote +
      mediaMarkup(message) +
      (body ? '<span class="inbox-message-body">' + text(body) + '</span>' : "") +
      '<span class="inbox-message-meta"><time>' + text(messageClock(message.created_at)) + '</time>' +
      (delivery ? '<span class="inbox-delivery' + (["failed", "unconfirmed"].includes(delivery) ? ' inbox-failed' : "") +
        '">' + text(statusText[delivery] || delivery) + '</span>' : "") +
      '</span>' +
      (outgoing && message.delivery_outcome_uncertain
        ? '<span class="inbox-delivery-warning"' +
          (retryWarningId ? ' id="' + retryWarningId + '"' : "") + ">" +
          (retryWarningId ? "Сообщение могло дойти. Повтор может создать дубль."
            : delivery === "sent" ? "Возможен дубль: исход одной из попыток неизвестен."
              : "Исход одной из попыток неизвестен. Возможна доставка.") + "</span>" : "") +
      (delivery === "unconfirmed"
        ? '<button type="button" class="button button-quiet inbox-check-send" data-inbox-retry="' +
          text(message.id) + '">Сверить и повторить</button>'
        : '<span class="inbox-message-actions">' +
          (message._sendRequest ? "" : '<button type="button" data-inbox-reply="' + text(message.id) +
            '" aria-label="Ответить на сообщение" title="Ответить">↶</button>') +
          (delivery === "failed" && (!message._sendRequest || message._replyUnavailable) && !retryTaken(message)
            ? '<button type="button" class="inbox-retry-action" data-inbox-retry="' +
              text(message.id) + '"' + (retryWarningId ? ' aria-describedby="' + retryWarningId + '"' : "") +
              '>Отправить заново</button>' : "") + '</span>') +
      '</article>';
  }).join("");
  const focusedRetry = reconcileHistory(list, markup, focusFrom, retryFocus);
  el("inbox-send").disabled = inbox.sending.has(inbox.current?.id);
  el("inbox-older")?.classList.toggle("hidden", !inbox.historyCursor);
  if (el("inbox-older")) el("inbox-older").disabled = inbox.historyLoading;
  status("inbox-history-status", inbox.historyLoading
    ? "Загружаем сообщения…" : inbox.historyError || (rows.length ? "" : "Сообщений пока нет."));
  renderReply();
  syncMedia();
  if (focusedRetry) {
    revealHistoryFocus(scroll, focusedRetry);
    return true;
  }
  if (preserveScroll) scroll.scrollTop = oldTop + scroll.scrollHeight - oldHeight;
  else if (atBottom || !oldHeight) scroll.scrollTop = scroll.scrollHeight;
  else scroll.scrollTop = oldTop;
}

async function loadMessages({ older = false, refresh = false } = {}) {
  if (!inbox.client || !inbox.current || (inbox.historyLoading && older)) return;
  const generation = ++inbox.historyRequest;
  inbox.historyController?.abort();
  const controller = new AbortController();
  inbox.historyController = controller;
  const client = inbox.client;
  const conversationId = inbox.current.id;
  const before = older ? inbox.historyCursor : null;
  if (older && !before) return;
  inbox.historyLoading = true;
  inbox.historyError = "";
  renderHistory();
  const list = el("inbox-history");
  const oldScrollHeight = list.scrollHeight;
  const oldTop = list.scrollTop;
  const wasAtBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 75;
  try {
    const response = await client.messages(conversationId, { before, limit: 50, signal: controller.signal });
    if (generation !== inbox.historyRequest || controller.signal.aborted || client !== inbox.client || inbox.current?.id !== conversationId || !isOpen()) return;
    const page = response.items || [];
    // Only overlap with confirmed history proves there is no unseen interval.
    const continuous = !refresh || page.some((item) => item.id === inbox.historyNewestId);
    const preserved = older || (refresh && continuous) ? inbox.messages : [];
    const byId = new Map(preserved.map((item) => [item.id, item]));
    for (const item of page) byId.set(item.id, item);
    inbox.messages = [...byId.values()].sort((a, b) => Number(a.id) - Number(b.id));
    let retryFocus = null;
    for (const row of page) {
      if (row.delivery_status === "sent") inbox.sentFiles.delete(row.id);
      // History exposes own_request_key only when the authenticated reader owns the request.
      if (row.direction !== "outgoing" || row.author_admin_telegram_id == null ||
          (inbox.actorId != null && row.author_admin_telegram_id !== inbox.actorId) ||
          !["queued", "sending", "sent", "failed"].includes(row.delivery_status)) continue;
      const attempt = inbox.pendingSends.get(row.own_request_key);
      if (attempt?.conversation_id === conversationId && row.conversation_id === conversationId) {
        retryFocus = acceptPending(attempt, row) ?? retryFocus;
      }
    }
    if (refresh && !continuous) inbox.seenIncoming.clear();
    if (!older) inbox.historyNewestId = page.at(-1)?.id ?? null;
    if (older || !refresh || !continuous) {
      inbox.historyCursor = response.next_cursor ?? null;
      inbox.historyOldestId = page[0]?.id ?? (older ? inbox.historyOldestId : null);
    }
    const { last_read_message_id: through, first_unread_message_id: firstUnread } = response;
    const knownId = (id) => id === null || (Number.isSafeInteger(id) && id > 0);
    inbox.firstUnread = knownId(through) && knownId(firstUnread) ? firstUnread : null;
    if (knownId(through) && through > inbox.readThrough) {
      inbox.readThrough = through;
      void loadSummary();
    }
    for (const seenId of inbox.seenIncoming) {
      if (seenId <= inbox.readThrough) inbox.seenIncoming.delete(seenId);
    }
    if (!renderHistory({ retryFocus })) {
      if (older) list.scrollTop = oldTop + list.scrollHeight - oldScrollHeight;
      else if (wasAtBottom || !refresh) list.scrollTop = list.scrollHeight;
      else list.scrollTop = oldTop;
    }
    return true;
  } catch (error) {
    if (generation === inbox.historyRequest && client === inbox.client && !isAbort(error)) {
      if (!handleRequestError(error)) inbox.historyError = error?.message || "Не удалось загрузить сообщения.";
    }
  } finally {
    if (inbox.historyController === controller) inbox.historyController = null;
    if (generation === inbox.historyRequest && client === inbox.client) {
      inbox.historyLoading = false;
      status("inbox-history-status", inbox.historyError ||
        (inbox.messages.length || pendingInHistory().length ? "" : "Сообщений пока нет."));
      el("inbox-older").disabled = false;
      el("inbox-older")?.classList.toggle("hidden", !inbox.historyCursor);
      void markRead();
    }
  }
}

function visibleIncomingIds() {
  const history = el("inbox-history");
  if (!isOpen() || el("inbox-history-screen")?.hidden ||
      document.visibilityState !== "visible" || !document.hasFocus() || !history) return [];
  const viewport = history.getBoundingClientRect();
  if (!viewport.width || !viewport.height) return [];
  const visible = [];
  for (const message of history.querySelectorAll(".inbox-message.is-incoming")) {
    const rect = message.getBoundingClientRect();
    const visibleHeight = Math.min(rect.bottom, viewport.bottom) - Math.max(rect.top, viewport.top);
    if (visibleHeight >= Math.min(24, rect.height / 2)) {
      const id = Number(message.dataset.inboxMessage);
      if (Number.isInteger(id) && id > 0) visible.push(id);
    }
  }
  return visible;
}

function unreadIncoming() {
  if (inbox.firstUnread === null) return [];
  const { firstUnread, readThrough, messages, historyOldestId } = inbox;
  // The first unread message may still be on an unopened page. If the marker
  // has since advanced, the loaded interval must reach that newer boundary.
  if (!messages.some((message) => message.id === firstUnread) &&
      !(firstUnread <= readThrough && historyOldestId !== null && historyOldestId <= readThrough)) {
    return [];
  }
  return messages.filter((message) => message.direction === "incoming" && message.id > readThrough);
}

async function markRead() {
  if (!inbox.client || !inbox.current || !isOpen() || el("inbox-history-screen")?.hidden ||
      document.visibilityState !== "visible" || !document.hasFocus()) return;
  for (const id of visibleIncomingIds()) {
    if (id > inbox.readThrough) inbox.seenIncoming.add(id);
  }
  if (inbox.historyLoading || inbox.historyError || inbox.readController) return;
  let lastSeen = null;
  for (const message of unreadIncoming()) {
    if (!inbox.seenIncoming.has(message.id)) break;
    lastSeen = message.id;
  }
  if (lastSeen === null) return;
  const client = inbox.client;
  const id = inbox.current.id;
  const controller = new AbortController();
  inbox.readController = controller;
  let saved = false;
  try {
    const result = await client.read(id, lastSeen, { signal: controller.signal });
    if (controller.signal.aborted || client !== inbox.client || inbox.current?.id !== id) return;
    if (Number(result.last_read_message_id) <= inbox.readThrough) return;
    inbox.readThrough = result.last_read_message_id;
    for (const seenId of inbox.seenIncoming) {
      if (seenId <= inbox.readThrough) inbox.seenIncoming.delete(seenId);
    }
    renderHistory();
    void loadSummary();
    saved = true;
  } catch (error) {
    if (!isAbort(error)) handleRequestError(error);
  } finally {
    if (inbox.readController === controller) inbox.readController = null;
    if (saved) void markRead();
  }
}

function reconcileFocusedHistory() {
  if (!inbox.current || !isOpen() || el("inbox-history-screen")?.hidden ||
      document.visibilityState !== "visible" || !document.hasFocus()) return;
  if (!inbox.historyLoading) void loadMessages({ refresh: true });
  void loadSummary();
}

async function openConversation(conversation, fromKeyboard = false) {
  rememberListPosition();
  ++inbox.newRequest;
  inbox.newController?.abort();
  clearTimeout(inbox.newSearchTimer);
  ++inbox.openRequest;
  inbox.openController?.abort();
  inbox.openingUser = false;
  inbox.historyController?.abort();
  inbox.readController?.abort();
  inbox.readController = null;
  leaveHistory();
  inbox.current = conversation;
  clearMedia();
  inbox.messages = [];
  inbox.seenIncoming.clear();
  inbox.authorLabels.clear();
  inbox.draftFile = null;
  inbox.draftPending = null;
  el("inbox-file").value = "";
  renderFilePreview();
  inbox.historyCursor = null;
  inbox.readThrough = 0;
  inbox.firstUnread = null;
  inbox.historyNewestId = null;
  inbox.historyOldestId = null;
  inbox.historyError = "";
  inbox.replyTo = null;
  ++inbox.historyRequest;
  el("inbox-list-screen").hidden = true;
  el("inbox-new-screen").hidden = true;
  el("inbox-history-screen").hidden = false;
  el("inbox-new").hidden = true;
  el("inbox-back").hidden = false;
  el("inbox-back").setAttribute("aria-label", "Назад к диалогам");
  el("inbox-title").textContent = "Личный диалог";
  const name = el("inbox-conversation-name");
  name.textContent = label(conversation.user);
  name.scrollTop = 0;
  el("inbox-text").value = "";
  resizeComposer();
  renderHistory();
  if (fromKeyboard) name.focus();
  else el("inbox-text").focus();
  await loadMessages();
}

async function openForUser(userId, user, fromKeyboard) {
  if (!inbox.client || inbox.openingUser) return;
  inbox.openingUser = true;
  const generation = ++inbox.openRequest;
  inbox.openController?.abort();
  const controller = new AbortController();
  inbox.openController = controller;
  const client = inbox.client;
  try {
    const result = await client.open(Number(userId), { signal: controller.signal });
    if (generation !== inbox.openRequest || controller.signal.aborted || client !== inbox.client || !isOpen()) return;
    const existing = inbox.conversations.find((item) => Number(item.id) === Number(result.conversation_id));
    await openConversation(existing || { id: result.conversation_id,
      user: { id: userId, full_name: user?.full_name, study_group_name: user?.study_group?.code },
      unread_count: 0 }, fromKeyboard);
  } catch (error) {
    if (!isAbort(error) && generation === inbox.openRequest && client === inbox.client &&
        !handleRequestError(error))
      status("inbox-new-status", error?.status === 404
        ? "Пользователь ещё не завершил регистрацию."
        : error?.message || "Не удалось открыть диалог.");
  } finally {
    if (inbox.openController === controller) inbox.openController = null;
    if (generation === inbox.openRequest) inbox.openingUser = false;
  }
}

function leaveHistory() {
  ++inbox.sendScope;
  el("inbox-retry-dialog")?.close();
  clearRetryReview();
  sendFeedback("inbox-compose-status", "");
  sendFeedback("inbox-retry-status", "");
}

function sendFeedback(node, message, pending = null) {
  status(node, message);
  if (pending) inbox.sendFeedbackOwners.set(node, pending);
  else inbox.sendFeedbackOwners.delete(node);
}

function retryTaken(message) {
  return inbox.replacedRetries.has(message.id) ||
    [...inbox.pendingSends.values()].some((row) => row._retryOf === message.id);
}

function replacementFocus(from, to) {
  const active = document.activeElement;
  return active?.closest("[data-inbox-message]")?.dataset.inboxMessage === String(from)
    ? { from: active, to } : null;
}

function acceptPending(pending, message) {
  inbox.pendingSends.delete(pending._sendRequest.idempotency_key);
  pending._accepted = true;
  for (const [node, owner] of inbox.sendFeedbackOwners) {
    if (owner === pending) sendFeedback(node, "");
  }
  if (pending._retryOf != null) inbox.replacedRetries.add(pending._retryOf);
  // Keep a small window of local uploads available if Telegram later rejects one.
  if (pending._sendRequest.file && message.delivery_status !== "sent") {
    inbox.sentFiles.set(message.id, pending._sendRequest.file);
    if (inbox.sentFiles.size > 3) inbox.sentFiles.delete(inbox.sentFiles.keys().next().value);
  }
  if (pending._retryOf != null) inbox.sentFiles.delete(pending._retryOf);
  return replacementFocus(pending.id, message.id);
}

function clearSubmittedFile(pending, draftEdit) {
  if (inbox.draftPending !== pending || inbox.draftEdit !== draftEdit) return;
  inbox.draftFile = null;
  inbox.draftPending = null;
  el("inbox-file").value = "";
  el("inbox-text").value = "";
  inbox.replyTo = null;
  resizeComposer();
  renderFilePreview();
}

async function deliverPending(pending, { draftEdit = null, retry = false, retryFrom = null } = {}) {
  const id = pending.conversation_id;
  if (!inbox.client || inbox.current?.id !== id || inbox.sending.has(id) || pending._accepted) return;
  const client = inbox.client;
  const scope = inbox.sendScope;
  const isCurrent = () => client === inbox.client && inbox.sendScope === scope && isOpen();
  const request = pending._sendRequest;
  const needsCheck = pending.delivery_status === "unconfirmed";
  const feedback = retry && !needsCheck ? "inbox-retry-status" : "inbox-compose-status";
  if (!retry && draftEdit != null) pending._draftEdit = draftEdit;
  inbox.sending.set(id, pending);
  pending.delivery_status = "sending";
  renderHistory({ retryFocus: retryFrom == null ? null : replacementFocus(retryFrom, pending.id) });
  let accepted = false;
  let retryFocus = null;
  try {
    if (needsCheck) {
      const loaded = await loadMessages({ refresh: true });
      if (pending._accepted) {
        if (isCurrent() && draftEdit != null) clearSubmittedFile(pending, draftEdit);
        return;
      }
      if (!loaded || !isCurrent()) {
        pending.delivery_status = "unconfirmed";
        if (isCurrent()) sendFeedback(feedback,
          "Не удалось сверить историю. Проверьте соединение и повторите сверку.", pending);
        return;
      }
    }
    const { message } = request.file ? await client.upload(id, request) : await client.send(id, request);
    if (client !== inbox.client) return;
    if (pending._accepted) {
      if (isCurrent() && draftEdit != null) clearSubmittedFile(pending, draftEdit);
      return;
    }
    if (!Number.isSafeInteger(message?.id)) throw new Error();
    if (isCurrent()) {
      // An SSE snapshot may already have a newer delivery status than the POST.
      const snapshot = inbox.messages.find((row) => row.id === message.id);
      retryFocus = acceptPending(pending, snapshot ?? message);
      if (!snapshot) inbox.messages.push(message);
      inbox.messages.sort((a, b) => a.id - b.id);
      if (draftEdit != null) clearSubmittedFile(pending, draftEdit);
    } else {
      acceptPending(pending, message);
    }
    accepted = true;
  } catch (error) {
    if (client !== inbox.client || handleRequestError(error) || pending._accepted) return;
    const uncertain = isUnconfirmedWrite(error);
    pending.delivery_status = uncertain ? "unconfirmed" : "failed";
    pending._replyUnavailable = error?.status === 404 && request.reply_to_message_id != null;
    if (!isCurrent()) {
      // A late failure must not paint an error in a view opened after the send.
      pending._hiddenScope = inbox.sendScope;
      return;
    }
    const message = pending._replyUnavailable
      ? "Исходная цитата недоступна. Выберите действие у сообщения."
      : uncertain ? "Сервер не подтвердил отправку. Сверьте историю через кнопку под этим сообщением."
        : error.message;
    sendFeedback(feedback, message, pending);
  } finally {
    if (inbox.sending.get(id) === pending) inbox.sending.delete(id);
    if (client === inbox.client && inbox.current?.id === id && isOpen()) {
      if (!isCurrent() && accepted) void loadMessages({ refresh: true });
      else {
        renderHistory({ retryFocus });
        const active = document.activeElement;
        if (needsCheck && isCurrent() && active?.dataset.inboxMessage === pending.id) {
          active.querySelector("[data-inbox-retry]")?.focus({ preventScroll: true });
        }
      }
    }
  }
}

function resizeComposer() {
  const field = el("inbox-text");
  if (!field) return;
  field.style.height = "44px";
  field.style.height = Math.min(140, Math.max(44, field.scrollHeight)) + "px";
}

function normalizedFile(file) {
  if (file.type) return file;
  const ext = file.name.split(".").at(-1)?.toLowerCase();
  const mimes = {
    jpg: "image/jpeg", jpeg: "image/jpeg", png: "image/png",
    pdf: "application/pdf", zip: "application/zip", txt: "text/plain",
    docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    pptx: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ogg: "audio/ogg", oga: "audio/ogg",
  };
  return mimes[ext] ? new File([file], file.name, { type: mimes[ext] }) : file;
}

function maxUploadBytes(kind) {
  return kind === "photo" ? MAX_PHOTO_BYTES : MAX_ATTACHMENT_BYTES;
}

function fileTooLargeText(kind) {
  return kind === "photo"
    ? "Фото превышает 10 МиБ. Выберите файл меньшего размера."
    : "Файл превышает 20 МБ. Выберите файл меньшего размера.";
}

function attachmentProblem(file, kind, caption) {
  if (file.size > maxUploadBytes(kind)) return fileTooLargeText(kind);
  if (!FILE_TYPES.has(file.type) || fileKind(file) !== kind)
    return "Выберите файл того же типа. Этот формат не подходит.";
  if (!file.size) return "Файл пуст.";
  if (caption.length > 1024) return "Подпись не должна превышать 1024 символа.";
  return "";
}

function chooseAttachment(file) {
  ++inbox.draftEdit;
  const normalized = file ? normalizedFile(file) : null;
  inbox.draftFile = normalized ? { file: normalized, kind: fileKind(normalized) } : null;
  inbox.draftPending = null;
  renderFilePreview();
  status("inbox-file-status", normalized ? attachmentProblem(normalized, inbox.draftFile.kind, "") : "");
}

function pendingSend(payload, retryOf = null) {
  const request = Object.freeze({ ...payload, idempotency_key: key() });
  const { file, kind = "text", caption = null, text = null } = request;
  const pending = {
    id: "pending-" + request.idempotency_key,
    conversation_id: inbox.current.id,
    direction: "outgoing",
    kind, text, caption,
    created_at: new Date().toISOString(),
    delivery_status: "queued",
    attachment: file ? { kind, filename: file.name, size: file.size, available: false } : null,
    _sendRequest: request,
    _retryOf: retryOf,
  };
  inbox.pendingSends.set(request.idempotency_key, pending);
  return pending;
}

function sendAttachment(caption, replyTo) {
  const { file, kind } = inbox.draftFile;
  const problem = attachmentProblem(file, kind, caption);
  if (problem) {
    status("inbox-file-status", problem);
    return;
  }
  const old = inbox.draftPending;
  if (old && old._sendRequest.file === file && old._sendRequest.caption === caption &&
      old._sendRequest.reply_to_message_id === replyTo) {
    if (old._accepted) {
      sendFeedback("inbox-compose-status", "Это вложение уже принято к отправке. Проверьте его в истории.");
    } else if (old._replyUnavailable) {
      reviewRetry(old);
    } else if (old.delivery_status === "unconfirmed") {
      sendFeedback("inbox-compose-status", "Сверьте историю через кнопку под этим вложением.", old);
    } else {
      sendFeedback("inbox-compose-status", "Проверьте подпись, вложение или цитату перед отправкой.");
    }
    return;
  }
  const pending = pendingSend({ file, kind, caption, reply_to_message_id: replyTo });
  inbox.draftPending = pending;
  status("inbox-file-status", "");
  void deliverPending(pending, { draftEdit: inbox.draftEdit });
}

function sendMessage(textValue, replyTo) {
  if (!textValue.trim()) return;
  const unconfirmed = [...inbox.pendingSends.values()].find((item) =>
    item.conversation_id === inbox.current.id && item.delivery_status === "unconfirmed" &&
    item._sendRequest.text === textValue && (item._sendRequest.reply_to_message_id ?? null) === replyTo);
  if (unconfirmed) {
    delete unconfirmed._hiddenScope;
    sendFeedback("inbox-compose-status", "Сверьте историю через кнопку под этим сообщением.", unconfirmed);
    renderHistory();
    return;
  }
  const pending = pendingSend({ text: textValue, reply_to_message_id: replyTo });
  el("inbox-text").value = "";
  resizeComposer();
  inbox.replyTo = null;
  void deliverPending(pending);
}

function clearRetryReview() {
  inbox.retryReview = null;
  for (const id of ["recipient", "body", "quote", "original-file", "file-status"]) {
    status("inbox-retry-" + id, "");
  }
  const file = el("inbox-retry-file");
  file.value = "";
  file.removeAttribute("accept");
  el("inbox-retry-file-label").hidden = true;
  el("inbox-retry-file-status").hidden = true;
  el("inbox-retry-uncertain").hidden = true;
  const confirm = el("inbox-retry-confirm");
  confirm.textContent = "Отправить заново";
  confirm.disabled = true;
  confirm.removeAttribute("aria-describedby");
  el("inbox-retry-dialog").removeAttribute("aria-describedby");
}

function closeRetryReview() {
  const review = inbox.retryReview;
  el("inbox-retry-dialog").close();
  clearRetryReview();
  if (!review || review.scope !== inbox.sendScope || !isOpen() ||
      document.activeElement?.closest("#inbox-history-screen")) return;
  const row = el("inbox-messages")?.querySelector(
    '[data-inbox-message="' + CSS.escape(String(review.message.id)) + '"]');
  (row?.querySelector("[data-inbox-retry]") ?? row ?? el("inbox-history"))?.focus({ preventScroll: true });
}

function retryPayload(review) {
  const reply_to_message_id = review.withoutQuote ? null : review.replyId;
  return review.message.kind === "text"
    ? { text: review.message.text, reply_to_message_id }
    : { file: review.file, kind: review.message.kind, caption: review.message.caption ?? "", reply_to_message_id };
}

function sendReviewedRetry(review) {
  const { message } = review;
  const previous = message._sendRequest;
  if (previous) inbox.pendingSends.delete(previous.idempotency_key);
  const pending = pendingSend(retryPayload(review), previous ? message._retryOf : message.id);
  if (inbox.draftPending === message) inbox.draftPending = pending;
  for (const [node, owner] of inbox.sendFeedbackOwners) {
    if (owner === message) inbox.sendFeedbackOwners.set(node, pending);
  }
  void deliverPending(pending, { retry: true, retryFrom: message.id });
}

function reviewRetry(message) {
  if (!inbox.current || inbox.sending.has(inbox.current.id) ||
      inbox.retryReview || retryTaken(message)) return;
  const request = message._sendRequest;
  if (message.delivery_status === "unconfirmed") {
    const draftEdit = inbox.draftPending === message && message._draftEdit === inbox.draftEdit
      ? inbox.draftEdit : null;
    void deliverPending(message, { retry: true, draftEdit });
    return;
  }
  const telegramReply = message.reply_to_telegram_message_id;
  // Older history responses omit the local target even for failed replies.
  const unknownQuote = !request && !Object.hasOwn(message, "reply_to_message_id") && telegramReply == null;
  const replyId = request?.reply_to_message_id ?? message.reply_to_message_id ??
    (telegramReply == null ? null : inbox.messages.find((row) => row.telegram_message_id === telegramReply)?.id);
  const quoted = inbox.messages.find((row) => row.id === replyId);
  const withoutQuote = unknownQuote || message._replyUnavailable || message.delivery_error_code === "reply_unavailable" ||
    (telegramReply != null && replyId == null) ||
    (quoted?.delivery_status === "failed" && quoted.telegram_message_id == null);
  const file = request?.file ?? inbox.sentFiles.get(message.id) ?? null;
  const needsFile = message.kind !== "text" && !file;
  const review = { message, file, needsFile, replyId, withoutQuote, scope: inbox.sendScope };
  if (!needsFile && !withoutQuote && !message.delivery_outcome_uncertain) {
    sendReviewedRetry(review);
    return;
  }
  inbox.retryReview = review;
  status("inbox-retry-recipient", "Получатель: " + label(inbox.current.user));
  status("inbox-retry-body", message.kind === "text" ? message.text : "Подпись: " + (message.caption || "без подписи"));
  const quoteDescription = unknownQuote ? "Старая версия истории не сообщает, была ли цитата." :
    withoutQuote ? "Исходная цитата недоступна." : replyId != null
      ? "Цитата: " + (quoted?.text || quoted?.caption || "исходное сообщение") : "Без цитаты";
  status("inbox-retry-quote", quoteDescription);
  const fileInput = el("inbox-retry-file");
  fileInput.accept = el("inbox-file").accept;
  el("inbox-retry-file-label").hidden = !needsFile;
  const originalName = message.attachment?.filename;
  status("inbox-retry-original-file", originalName ? "Выберите файл. Исходный: " + originalName : "Выберите исходный файл");
  el("inbox-retry-file-status").hidden = !file;
  status("inbox-retry-file-status", file ? "Файл: " + file.name : "");
  el("inbox-retry-uncertain").hidden = !message.delivery_outcome_uncertain;
  const confirm = el("inbox-retry-confirm");
  confirm.textContent = withoutQuote ? "Отправить без цитаты" : "Отправить заново";
  confirm.disabled = needsFile;
  const retryDialog = el("inbox-retry-dialog");
  const description = message.delivery_outcome_uncertain
    ? "inbox-retry-quote inbox-retry-uncertain" : "inbox-retry-quote";
  retryDialog.setAttribute("aria-describedby", description);
  confirm.setAttribute("aria-describedby", "inbox-retry-recipient " + description);
  retryDialog.showModal();
}

function openInbox() {
  if (!inbox.client || isOpen()) return;
  const opener = document.activeElement;
  // Escape can close the dialog before the browser delivers its close event.
  cleanupClosedInbox({ restoreFocus: false });
  inbox.opener = opener;
  dialog().showModal();
  const back = telegramWebApp()?.BackButton;
  inbox.backHandler = navigateBack;
  back?.onClick?.(inbox.backHandler);
  back?.show?.();
  renderGroups();
  showList({ reset: true });
}

function navigateBack() {
  if (el("inbox-retry-dialog").open) {
    closeRetryReview();
    return;
  }
  if (backFromCampaignReview()) return;
  if (!el("inbox-list-screen")?.hidden) closeInbox();
  else showList();
}

function closeInbox() {
  if (isOpen()) {
    dialog().close();
    cleanupClosedInbox();
  }
}

function cleanupClosedInbox({ restoreFocus = true } = {}) {
  const { backHandler, opener } = inbox;
  // A queued close event may run after the dialog has been reopened.
  if (isOpen() || !backHandler) return;
  inbox.backHandler = null;
  inbox.opener = null;
  leaveHistory();
  leaveCampaignScreens();
  cancelListRequest();
  ++inbox.historyRequest;
  ++inbox.summaryRequest;
  ++inbox.openRequest;
  cancelRequests();
  inbox.openingUser = false;
  clearTimeout(inbox.newSearchTimer);
  const back = telegramWebApp()?.BackButton;
  back?.offClick?.(backHandler);
  back?.hide?.();
  clearMedia();
  if (!restoreFocus) return;
  const active = document.activeElement;
  // Native close can restore focus before this handler runs. A later Tab takes precedence.
  if (active && active !== document.body && active !== document.documentElement && !dialog()?.contains(active)) return;
  if (opener?.isConnected && !opener.closest(".hidden, [hidden]")) opener.focus();
}

export function syncInboxViewport(updateViewport) {
  const history = el("inbox-history");
  const height = history?.clientHeight;
  const wasAtBottom = height && history.scrollHeight - history.scrollTop - height <= 2;
  updateViewport();
  // Keep the last message visible when the keyboard shrinks the history.
  if (wasAtBottom && history.clientHeight < height) history.scrollTop = history.scrollHeight;
}

export function configureInboxClient(client, { actorId = null } = {}) {
  if (client !== null && (!client || ["summary", "conversations", "users", "open", "messages", "send", "upload", "download", "read"].some((method) => typeof client[method] !== "function")))
    throw new TypeError("Inbox client does not implement contract #24");
  if (isOpen()) closeInbox();
  inbox.sending.clear();
  inbox.pendingSends.clear();
  inbox.replacedRetries.clear();
  inbox.sentFiles.clear();
  inbox.client = client;
  inbox.actorId = client ? actorId : null;
  inbox.unread = 0;
  if (!client) {
    leaveCampaignScreens();
    cancelRequests();
    ++inbox.summaryRequest;
    inbox.conversations = [];
    inbox.messages = [];
    inbox.draftFile = null;
    inbox.draftPending = null;
    el("inbox-send").disabled = false;
    el("inbox-text").value = "";
    el("inbox-file").value = "";
    sendFeedback("inbox-compose-status", "");
    resizeComposer();
    renderFilePreview();
    inbox.newUsers = [];
    inbox.seenIncoming.clear();
    inbox.authorLabels.clear();
    inbox.current = null;
    inbox.nextCursor = null;
    inbox.historyCursor = null;
    inbox.listError = "";
    inbox.historyError = "";
    el("inbox-conversations")?.replaceChildren();
    el("inbox-history")?.replaceChildren();
  }
  paintBadge();
  el("inbox-open")?.classList.toggle("hidden", !client);
  const hasCampaigns = Boolean(client?.campaignPreview && client?.campaignList);
  el("inbox-campaign-new")?.classList.toggle("hidden", !hasCampaigns);
  el("inbox-campaign-history")?.classList.toggle("hidden", !hasCampaigns);
  if (client) void loadSummary();
}

export function bindInbox() {
  if (bound) return;
  bound = true;
  window.addEventListener("pagehide", () => {
    if (!inbox.documentDownloads.size) return;
    clearDocumentDownloads();
    if (isOpen()) renderHistory({ preserveScroll: true });
  });
  el("inbox-open")?.addEventListener("click", openInbox);
  bindCampaignControls();
  el("inbox-campaign-new")?.addEventListener("click", () =>
    openCampaignCompose(inbox.client, handleRequestError));
  el("inbox-campaign-history")?.addEventListener("click", () =>
    openCampaignHistory(inbox.client, handleRequestError));
  el("inbox-close")?.addEventListener("click", closeInbox);
  el("inbox-back")?.addEventListener("click", navigateBack);
  el("inbox-new")?.addEventListener("click", showNewDialog);
  el("inbox-new-search")?.addEventListener("input", (event) => {
    inbox.newQuery = event.target.value;
    ++inbox.newRequest;
    clearTimeout(inbox.newSearchTimer);
    inbox.newController?.abort();
    inbox.newSearchTimer = window.setTimeout(() => void loadNewUsers(true), SEARCH_DEBOUNCE_MS);
  });
  el("inbox-new-group")?.addEventListener("change", (event) => {
    inbox.newGroup = event.target.value;
    ++inbox.newRequest;
    clearTimeout(inbox.newSearchTimer);
    void loadNewUsers(true);
  });
  el("inbox-new-more")?.addEventListener("click", () => void loadNewUsers());
  el("inbox-new-retry")?.addEventListener("click", () => void loadNewUsers(true));
  el("inbox-new-users")?.addEventListener("click", (event) => {
    const row = event.target.closest("[data-inbox-new-user]");
    if (!row) return;
    const user = inbox.newUsers.find((item) => Number(item.id) === Number(row.dataset.inboxNewUser));
    if (user) void openForUser(user.id, user, event.detail === 0);
  });
  dialog()?.addEventListener("cancel", (event) => {
    if (backFromCampaignReview()) event.preventDefault();
  });
  dialog()?.addEventListener("close", () => cleanupClosedInbox());
  el("inbox-search")?.addEventListener("input", (event) => {
    inbox.query = event.target.value;
    resetList({ debounce: true });
  });
  el("inbox-group")?.addEventListener("change", (event) => {
    inbox.group = event.target.value;
    resetList();
  });
  el("inbox-more")?.addEventListener("click", () => void loadConversations("more"));
  el("inbox-list-retry")?.addEventListener("click", () => {
    if (inbox.listRetry) void loadConversations(inbox.listRetry.mode, inbox.listRetry.depth);
  });
  el("inbox-older")?.addEventListener("click", () => void loadMessages({ older: true }));
  el("inbox-conversations")?.addEventListener("keydown", (event) => {
    const list = event.currentTarget;
    if (event.target !== list || event.key !== "Tab" || event.shiftKey) return;
    const viewport = list.getBoundingClientRect();
    const row = [...list.children].find((item) => {
      const bounds = item.getBoundingClientRect();
      return bounds.top >= viewport.top && bounds.bottom <= viewport.bottom;
    });
    if (row) {
      event.preventDefault();
      row.focus({ preventScroll: true });
    }
  });
  el("inbox-conversations")?.addEventListener("click", (event) => {
    const row = event.target.closest("[data-inbox-conversation]");
    if (!row) return;
    const item = inbox.conversations.find((conversation) => conversation.id === Number(row.dataset.inboxConversation));
    if (item) void openConversation(item, event.detail === 0);
  });
  el("inbox-history")?.addEventListener("click", (event) => {
    const reply = event.target.closest("[data-inbox-reply]");
    const retry = event.target.closest("[data-inbox-retry]");
    const jump = event.target.closest("[data-inbox-jump]");
    if (jump) {
      const target = el("inbox-messages")?.querySelector(
        '[data-inbox-message="' + Number(jump.dataset.inboxJump) + '"]');
      target?.scrollIntoView({ block: "center", behavior: "smooth" });
      target?.focus({ preventScroll: true });
    }
    const photo = event.target.closest("[data-inbox-view-photo]");
    const voice = event.target.closest("[data-inbox-load-voice]");
    const download = event.target.closest("[data-inbox-download]");
    const reload = event.target.closest("[data-inbox-reload-media]");
    const mediaTarget = photo || voice || download || reload;
    if (mediaTarget) {
      const messageId = Number(photo?.dataset.inboxViewPhoto || voice?.dataset.inboxLoadVoice ||
        download?.dataset.inboxDownload || reload?.dataset.inboxReloadMedia);
      const message = inbox.messages.find((item) => Number(item.id) === messageId);
      if (message) {
        if (message.kind === "document" && (download || reload)) {
          void downloadDocument(message, mediaTarget);
        } else if (download) void loadMedia(message, { download: true });
        else if (voice || reload) {
          const focusFrom = message.kind === "voice" && event.detail === 0 &&
            document.activeElement === mediaTarget ? mediaTarget : null;
          void loadMedia(message, { focusFrom });
        } else if (photo) {
          inbox.viewerPendingId = messageId;
          const show = (url) => {
            inbox.viewerPendingId = null;
            if (!url || inbox.current?.id !== message.conversation_id || !isOpen()) return;
            const viewer = el("inbox-photo-viewer");
            viewer.dataset.mediaId = String(messageId);
            touchMedia(messageId);
            el("inbox-photo-full").src = url;
            viewer.showModal();
          };
          const url = inbox.mediaUrls.get(messageId);
          if (url) show(url);
          else void loadMedia(message).then(show);
        }
      }
    }
    if (reply) {
      const message = inbox.messages.find((item) => String(item.id) === reply.dataset.inboxReply);
      if (message && Number.isInteger(Number(message.id))) {
        ++inbox.draftEdit;
        inbox.replyTo = Number(message.id);
        renderReply();
        el("inbox-text").focus();
      }
    }
    if (retry) {
      const id = retry.dataset.inboxRetry;
      const message = inbox.pendingSends.get(id.slice("pending-".length)) ??
        inbox.messages.find((item) => String(item.id) === id);
      if (message && ["failed", "unconfirmed"].includes(message.delivery_status)) reviewRetry(message);
    }
  });
  el("inbox-history")?.addEventListener("scroll", (event) => {
    const list = event.target;
    if (list.scrollTop < 48 && inbox.historyCursor && !inbox.historyLoading)
      void loadMessages({ older: true });
    void markRead();
    trimMediaCache();
  }, { passive: true });
  document.addEventListener("visibilitychange", reconcileFocusedHistory);
  window.addEventListener("focus", reconcileFocusedHistory);
  el("inbox-reply")?.addEventListener("click", (event) => {
    if (!event.target.closest("#inbox-clear-reply")) return;
    ++inbox.draftEdit;
    inbox.replyTo = null;
    renderReply();
    el("inbox-text").focus();
  });
  el("inbox-text")?.addEventListener("input", () => {
    ++inbox.draftEdit;
    resizeComposer();
  });
  el("inbox-retry-dialog")?.addEventListener("cancel", (event) => {
    event.preventDefault();
    closeRetryReview();
  });
  el("inbox-retry-cancel")?.addEventListener("click", closeRetryReview);
  el("inbox-retry-file")?.addEventListener("change", (event) => {
    const review = inbox.retryReview;
    if (!review) return;
    const selected = event.target.files?.[0];
    const file = selected ? normalizedFile(selected) : null;
    const error = file ? attachmentProblem(file, review.message.kind, review.message.caption ?? "") : "";
    review.file = error ? null : file;
    el("inbox-retry-confirm").disabled = !review.file;
    el("inbox-retry-file-status").hidden = !file;
    status("inbox-retry-file-status", error || (file ? "Выбран файл: " + file.name : ""));
  });
  el("inbox-retry-form")?.addEventListener("submit", (event) => {
    event.preventDefault();
    const review = inbox.retryReview;
    if (!review || review.scope !== inbox.sendScope || inbox.sending.has(inbox.current?.id) ||
        (review.needsFile && !review.file)) return;
    const source = review.message;
    const latest = inbox.messages.find((row) => row.id === source.id);
    // Delivery can change while the confirmation is open.
    const stillFailed = source._sendRequest ? inbox.pendingSends.has(source._sendRequest.idempotency_key)
      : latest?.delivery_status === "failed" && !retryTaken(source);
    closeRetryReview();
    if (stillFailed) sendReviewedRetry(review);
    else sendFeedback("inbox-retry-status", "Состояние сообщения изменилось. Проверьте историю.");
  });
  el("inbox-photo-close")?.addEventListener("click", () => el("inbox-photo-viewer")?.close());
  el("inbox-photo-viewer")?.addEventListener("close", (event) => {
    delete event.target.dataset.mediaId;
    trimMediaCache();
  });
  el("inbox-photo-viewer")?.addEventListener("click", (event) => {
    if (event.target.id === "inbox-photo-viewer") event.target.close();
  });
  el("inbox-file")?.addEventListener("change", (event) => {
    chooseAttachment(event.target.files?.[0] || null);
  });
  el("inbox-file-preview")?.addEventListener("click", (event) => {
    if (!event.target.closest("#inbox-remove-file")) return;
    ++inbox.draftEdit;
    inbox.draftFile = null;
    inbox.draftPending = null;
    el("inbox-file").value = "";
    renderFilePreview();
  });
  el("inbox-composer")?.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!inbox.client || !inbox.current || inbox.sending.has(inbox.current.id)) return;
    sendFeedback("inbox-compose-status", "");
    if (inbox.draftFile) sendAttachment(el("inbox-text").value, inbox.replyTo);
    else void sendMessage(el("inbox-text").value, inbox.replyTo);
  });
}

export function refreshInboxFromEvent(conversationId = null, { reconnect = false } = {}) {
  if (!inbox.client) return;
  void loadSummary();
  if (!isOpen()) return;
  if (campaignsActive()) {
    refreshCampaignsFromEvent();
    return;
  }
  if (!el("inbox-list-screen")?.hidden || inbox.current) scheduleListRefresh();
  if (el("inbox-list-screen")?.hidden && inbox.current &&
      (reconnect || conversationId == null || Number(inbox.current.id) === Number(conversationId))) {
    void loadMessages({ refresh: true });
  }
}
