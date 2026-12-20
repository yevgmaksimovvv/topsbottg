import { disableAdminControls } from "./admins.js";
import { SEARCH_DEBOUNCE_MS } from "./constants.js";
import { setToast, state } from "./store.js";
import { telegramWebApp } from "./telegram.js";
import { fileSize, MAX_ATTACHMENT_BYTES } from "./inbox-attachments.js";
import { el, label, status, text } from "./inbox-dom.js";
import { createInboxEditor } from "./inbox-editor.js";
import { createInboxList } from "./inbox-list.js";
import { createInboxReadProgress } from "./inbox-read.js";
import {
  backFromCampaignReview, bindCampaignControls, campaignsActive, leaveCampaignScreens,
  openCampaignCompose, openCampaignHistory, refreshCampaignsFromEvent, resetCampaignSession,
} from "./campaigns.js";

const inbox = {
  client: null,
  actorId: null,
  summaryController: null,
  summaryPending: false,
  summaryRequest: 0,
  historyController: null,
  previousTextPage: null,
  openController: null,
  openRequest: 0,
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
  historyNewestId: null,
  historyOldestId: null,
  authorLabels: new Map(),
  unread: 0,
  opener: null,
  backHandler: null,
  openingUser: false,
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

const dialog = () => el("inbox-dialog");
const isOpen = () => Boolean(dialog()?.open);
const canReadHistory = () => isOpen() && !el("inbox-history-screen")?.hidden &&
  document.visibilityState === "visible" && document.hasFocus();

const conversations = createInboxList({
  getClient: () => inbox.client,
  isOpen,
  canRefresh: () => !el("inbox-list-screen")?.hidden || inbox.current !== null,
  handleRequestError,
});
const editor = createInboxEditor({
  getView: () => ({ client: inbox.client, conversation: inbox.current, messages: inbox.messages }),
  isOpen,
  handleRequestError,
  loadMessages,
  renderHistory,
  addMessage(message) {
    inbox.messages.push(message);
    inbox.messages.sort((a, b) => a.id - b.id);
  },
});
const readProgress = createInboxReadProgress({
  getView: () => ({
    client: inbox.client, conversationId: inbox.current?.id, messages: inbox.messages,
    oldestId: inbox.historyOldestId, blocked: inbox.historyLoading || inbox.historyError,
  }),
  canRead: canReadHistory,
  visibleIncomingIds,
  onSaved() {
    renderHistory();
    void loadSummary();
  },
  handleRequestError,
});

const statusText = {
  queued: "В очереди",
  sending: "Отправляется",
  sent: "Отправлено",
  failed: "Ошибка отправки",
  unconfirmed: "Результат неизвестен",
};
const MAX_MEDIA_CACHE_BYTES = 32 * 1024 * 1024;
const MAX_MEDIA_CACHE_ITEMS = 8;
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
  readProgress.reset();
  for (const prop of ["summaryController", "historyController", "openController", "newController"]) {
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
  if (inbox.summaryController && !inbox.summaryController.signal.aborted) {
    inbox.summaryPending = true;
    return;
  }
  inbox.summaryPending = false;
  const requestId = ++inbox.summaryRequest;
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
    if (inbox.summaryController === controller) {
      inbox.summaryController = null;
      if (inbox.summaryPending && !controller.signal.aborted) void loadSummary();
    }
  }
}

function renderGroups() {
  for (const [id, selected] of [["inbox-group", conversations.group], ["inbox-new-group", inbox.newGroup]]) {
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
  conversations.rememberPosition();
  conversations.cancel();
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
  // Retain one already viewed text page only while navigating inside this dialog.
  // Never reuse media, delivery controls or a read cursor from a previous view.
  if (inbox.current && !inbox.historyError && !inbox.historyLoading) {
    const page = inbox.messages.slice(-50);
    inbox.previousTextPage = page.every((item) => item.kind === "text" && !item._sendRequest &&
      (item.direction === "incoming" || item.delivery_status === "sent"))
      ? { id: inbox.current.id, page } : null;
  }
  resetHistory();
  ++inbox.newRequest;
  ++inbox.openRequest;
  inbox.openController?.abort();
  inbox.openingUser = false;
  inbox.newController?.abort();
  clearTimeout(inbox.newSearchTimer);
  el("inbox-list-screen").hidden = false;
  conversations.restorePosition();
  el("inbox-history-screen").hidden = true;
  el("inbox-new-screen").hidden = true;
  el("inbox-new").hidden = false;
  el("inbox-back").hidden = true;
  el("inbox-title").textContent = "Сообщения";
  el("inbox-search")?.focus();
  conversations.resume({ reset });
}

const clockFormat = new Intl.DateTimeFormat("ru-RU", { hour: "2-digit", minute: "2-digit" });

function messageClock(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? ""
    : clockFormat.format(date);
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

function renderHistory({ preserveScroll = false, focusFrom = null, retryFocus = null } = {}) {
  const scroll = el("inbox-history");
  const list = el("inbox-messages");
  if (!scroll || !list) return;
  const oldHeight = scroll.scrollHeight;
  const oldTop = scroll.scrollTop;
  const atBottom = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 75;
  const unreadStart = readProgress.unreadIncoming(inbox.messages, inbox.historyOldestId)[0]?.id;
  for (const message of inbox.messages) {
    if (message.direction !== "outgoing" || message.author_admin_telegram_id == null) continue;
    const id = String(message.author_admin_telegram_id);
    if (!inbox.authorLabels.has(id)) {
      inbox.authorLabels.set(id, "Администратор " + (inbox.authorLabels.size + 1));
    }
  }
  const multipleAuthors = inbox.authorLabels.size > 1;
  const byId = new Map(inbox.messages.map((item) => [Number(item.id), item]));
  const byTelegram = new Map(inbox.messages.filter((item) => item.telegram_message_id != null)
    .map((item) => [Number(item.telegram_message_id), item]));
  const rows = [...inbox.messages, ...editor.pendingInHistory()];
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
      ? byId.get(Number(replyId))
      : message.reply_to_telegram_message_id == null ? null
        : byTelegram.get(Number(message.reply_to_telegram_message_id));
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
          (delivery === "failed" && (!message._sendRequest || message._replyUnavailable) && !editor.retryTaken(message)
            ? '<button type="button" class="inbox-retry-action" data-inbox-retry="' +
              text(message.id) + '"' + (retryWarningId ? ' aria-describedby="' + retryWarningId + '"' : "") +
              '>Отправить заново</button>' : "") + '</span>') +
      '</article>';
  }).join("");
  const focusedRetry = reconcileHistory(list, markup, focusFrom, retryFocus);
  el("inbox-older")?.classList.toggle("hidden", !inbox.historyCursor);
  if (el("inbox-older")) el("inbox-older").disabled = inbox.historyLoading;
  status("inbox-history-status", inbox.historyLoading
    ? "Загружаем сообщения…" : inbox.historyError || (rows.length ? "" : "Сообщений пока нет."));
  editor.sync();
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
  const before = older ? inbox.historyCursor : null;
  if (older && !before) return;
  const generation = ++inbox.historyRequest;
  inbox.historyController?.abort();
  const controller = new AbortController();
  inbox.historyController = controller;
  const client = inbox.client;
  const conversationId = inbox.current.id;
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
    const retryFocus = editor.reconcilePage(page, inbox.actorId, conversationId);
    if (!older) inbox.historyNewestId = page.at(-1)?.id ?? null;
    if (older || !refresh || !continuous) {
      inbox.historyCursor = response.next_cursor ?? null;
      inbox.historyOldestId = page[0]?.id ?? (older ? inbox.historyOldestId : null);
    }
    if (readProgress.reconcilePage(response, continuous)) void loadSummary();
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
        (inbox.messages.length || editor.pendingInHistory().length ? "" : "Сообщений пока нет."));
      el("inbox-older").disabled = false;
      el("inbox-older")?.classList.toggle("hidden", !inbox.historyCursor);
      void readProgress.markRead();
    }
  }
}

function visibleIncomingIds() {
  const history = el("inbox-history");
  if (!history) return [];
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

function reconcileFocusedHistory() {
  inbox.previousTextPage = null;
  if (!inbox.current || !canReadHistory()) return;
  if (!inbox.historyLoading) void loadMessages({ refresh: true });
  void loadSummary();
}

function resetHistory() {
  ++inbox.historyRequest;
  inbox.historyController?.abort();
  inbox.historyController = null;
  inbox.historyLoading = false;
  readProgress.reset();
  editor.leave();
  clearMedia();
  inbox.current = null;
  inbox.messages = [];
  inbox.authorLabels.clear();
  inbox.historyCursor = null;
  inbox.historyNewestId = null;
  inbox.historyOldestId = null;
  inbox.historyError = "";
  el("inbox-messages")?.replaceChildren();
}

async function openConversation(conversation, fromKeyboard = false) {
  conversations.rememberPosition();
  ++inbox.newRequest;
  inbox.newController?.abort();
  clearTimeout(inbox.newSearchTimer);
  ++inbox.openRequest;
  inbox.openController?.abort();
  inbox.openingUser = false;
  resetHistory();
  inbox.current = conversation;
  if (inbox.previousTextPage?.id === conversation.id) inbox.messages = inbox.previousTextPage.page;
  inbox.previousTextPage = null;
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
  const loading = loadMessages();
  if (fromKeyboard) name.focus();
  else el("inbox-text").focus();
  await loading;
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
    const existing = conversations.find(result.conversation_id);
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
  showList();
}

function navigateBack() {
  if (el("inbox-retry-dialog").open) {
    editor.closeRetryReview();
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
  inbox.previousTextPage = null;
  inbox.backHandler = null;
  inbox.opener = null;
  resetHistory();
  leaveCampaignScreens();
  conversations.cancel();
  ++inbox.newRequest;
  ++inbox.summaryRequest;
  ++inbox.openRequest;
  cancelRequests();
  inbox.openingUser = false;
  clearTimeout(inbox.newSearchTimer);
  const back = telegramWebApp()?.BackButton;
  back?.offClick?.(backHandler);
  back?.hide?.();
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
  else if (inbox.backHandler) cleanupClosedInbox({ restoreFocus: false });
  editor.resetSession();
  inbox.previousTextPage = null;
  if (client !== inbox.client) conversations.clear();
  if (!client || actorId !== inbox.actorId) resetCampaignSession();
  inbox.client = client;
  inbox.actorId = client ? actorId : null;
  inbox.unread = 0;
  if (!client) {
    leaveCampaignScreens();
    cancelRequests();
    ++inbox.summaryRequest;
    inbox.newUsers = [];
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
  conversations.bind(openConversation);
  editor.bind();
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
  el("inbox-older")?.addEventListener("click", () => void loadMessages({ older: true }));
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
    if (reply) editor.replyTo(reply.dataset.inboxReply);
    if (retry) editor.retry(retry.dataset.inboxRetry);
  });
  el("inbox-history")?.addEventListener("scroll", (event) => {
    const list = event.target;
    if (list.scrollTop < 48 && inbox.historyCursor && !inbox.historyLoading)
      void loadMessages({ older: true });
    void readProgress.markRead();
    trimMediaCache();
  }, { passive: true });
  document.addEventListener("visibilitychange", reconcileFocusedHistory);
  window.addEventListener("focus", reconcileFocusedHistory);
  el("inbox-photo-close")?.addEventListener("click", () => el("inbox-photo-viewer")?.close());
  el("inbox-photo-viewer")?.addEventListener("close", (event) => {
    delete event.target.dataset.mediaId;
    trimMediaCache();
  });
  el("inbox-photo-viewer")?.addEventListener("click", (event) => {
    if (event.target.id === "inbox-photo-viewer") event.target.close();
  });
}

export function refreshInboxFromEvent(conversationId = null, { reconnect = false } = {}) {
  if (!inbox.client) return;
  inbox.previousTextPage = null;
  void loadSummary();
  if (!isOpen()) return;
  if (campaignsActive()) {
    refreshCampaignsFromEvent();
    return;
  }
  if (!el("inbox-list-screen")?.hidden || inbox.current) conversations.scheduleRefresh();
  if (el("inbox-list-screen")?.hidden && inbox.current &&
      (reconnect || conversationId == null || Number(inbox.current.id) === Number(conversationId))) {
    void loadMessages({ refresh: true });
  }
}
