import { disableAdminControls, invalidateDirectory, markDirectoryStale, renderAdminGroups } from "./admins.js";
import { clearConfirmation } from "./confirmation-dialog.js";
import { API_TIMEOUT_MS } from "./constants.js";
import {
  state,
  PAYMENT_MARK_UNCONFIRMED,
  $,
  canUseApi,
  clearError,
  payoutMemberIds,
  savePayoutSelection,
  setError,
  setLoading,
  setToast,
  syncComposerFields,
  syncFilterInputs,
} from "./store.js";
import { renderApp } from "./render-app.js";
import {
  renderActionState,
  renderCurrentPayout,
  renderNotifications,
  renderPayouts,
} from "./render-common.js";
import { renderUsers } from "./render-users.js";

import { canRetryRecipient, renderRecipients } from "./render-recipients.js";
import {
  createPayout as renderCreatePayout,
  sendPayout as renderSendPayout,
} from "./render-payouts.js";

let inboxModule = null;

export async function prepareInbox(authorization) {
  const initData = state.initData;
  try {
    const actorId = await authorization;
    if (initData !== state.initData || !state.adminRole || !canUseApi()) return;
    // After authorization, start the inbox graph in a single network round.
    const [inbox, client] = await Promise.all([
      import("./inbox.js"), import("./inbox-client.js"), import("./inbox-dom.js"),
      import("./inbox-editor.js"), import("./inbox-list.js"), import("./inbox-read.js"),
      import("./inbox-attachments.js"), import("./campaigns.js"),
    ]);
    if (initData !== state.initData || !state.adminRole || !canUseApi()) return;
    inboxModule = inbox;
    inbox.bindInbox();
    inbox.configureInboxClient(client.createInboxApiClient(api), { actorId });
  } catch {
    if (state.initData !== initData || !canUseApi()) return;
    setToast("Не удалось загрузить переписку. Откройте приложение заново.", "warning");
    renderNotifications();
  }
}

export function updateViewport(update) {
  if (inboxModule) inboxModule.syncInboxViewport(update);
  else update();
}

let adminEventsSource = null;
let adminEventsStartPromise = null;
let adminEventsRetryTimer = null;
let adminEventsReconnectAttempts = 0;
let adminEventsGeneration = 0;
let adminEventsDesired = false;
let adminEventsWarningShown = false;
const selectedRefreshPromises = new Map();
// Only the immediately preceding roster, without snapshots, notes or replies.
let previousList = null;
const archivedDuringRead = new Set();
let payoutsRefreshPromise = null;
let payoutsRecovery = null;
let markPaidInFlight = false;

function isJsonResponse(response) {
  const contentType = response.headers.get("content-type") || "";
  return contentType.includes("application/json");
}

const SESSION_ERROR = "Требуется вход через Telegram. Откройте Mini App заново.";
const ACCESS_ERROR = "Недостаточно прав администратора. Проверьте доступ и откройте Mini App заново.";
const PAYOUT_CONFLICTS = new Map([
  ["payout_create_key_conflict", "Этот запрос уже использован для других данных. Проверьте историю выплат."],
  ["payout_create_hidden", "Созданная ранее выплата скрыта."],
  ["payout_closed", "Выплата закрыта. Отметка оплаты недоступна."],
  ["payout_cancelled", "Выплата отменена. Отметка оплаты недоступна."],
  ["payout_sending", "Дождитесь завершения рассылки, чтобы скрыть выплату."],
  ["payout_status_changed", "Статус выплаты изменился. Проверьте её в истории и подтвердите действие заново."],
  ["payout_recipient_set_changed", "Состав получателей изменился. Проверьте обновлённый список."],
  ["payout_recipients_unregistered", "Проверьте регистрацию получателей."],
  ["payment_details_changed", "Реквизиты изменились. Проверьте актуальные данные перед подтверждением оплаты."],
]);

const RETRY_DELIVERY_ERRORS = new Map([
  ["Повторная отправка для этой выплаты недоступна.", "Повтор доставки недоступен. Проверьте выплату."],
  ["recipient can only be retried from failed", "Статус доставки изменился. Проверьте получателя."],
  ["Статус доставки изменился. Проверьте получателя.", "Статус доставки изменился. Проверьте получателя."],
  ["Telegram временно ограничил отправку. Повтор пока недоступен.", "Telegram временно ограничил отправку. Повтор пока недоступен."],
  ["Telegram окончательно отклонил сообщение.", "Telegram окончательно отклонил сообщение."],
  ["Исход отправки неизвестен. Проверьте Telegram.", "Исход отправки неизвестен. Проверьте Telegram."],
]);

function payoutNoticeLengthMessage(detail) {
  if (typeof detail !== "string") return null;
  const match = /^Итоговое уведомление превышает 4096 символов\. Проблемных получателей — ([1-9][0-9]*)\.$/.exec(detail);
  // A JavaScript end anchor can also match immediately before a final line break.
  if (!match || match[0] !== detail) return null;
  const count = Number(match[1]);
  if (!Number.isSafeInteger(count)) return null;
  return `Итоговое уведомление превышает 4096 символов. Проблемных получателей — ${count}.`;
}

export function isUnconfirmedWrite(error) {
  return !error.status || error.status === 408 || error.status >= 500;
}

function requestErrorMessage(path, method, status, code) {
  if (status === 401) return SESSION_ERROR;
  if (status === 403) return ACCESS_ERROR;

  const rights = path.startsWith("/admin/admin-");
  const payouts = path.startsWith("/admin/payouts");
  const chat = path.startsWith("/admin/conversations") || path.startsWith("/admin/chat-messages");
  const campaign = path.startsWith("/admin/message-campaigns");
  const readOnly = method === "GET" || path.endsWith("/preview") ||
    path.endsWith("/send-preview") || path.endsWith("/download-ticket");
  const check = rights ? "Обновите список прав и приглашений и проверьте, применилось ли изменение."
    : payouts ? "Откройте выплату в истории и проверьте её состояние."
      : chat ? "Обновите диалог и проверьте, появилось ли сообщение."
        : campaign ? "Проверьте рассылку в истории." : "Обновите данные и проверьте состояние.";

  if (isUnconfirmedWrite({ status })) {
    if (!readOnly) return `Результат действия неизвестен. ${check}`;
    return rights
      ? "Не удалось получить данные. Повторите поиск или обновите список."
      : "Приложение временно недоступно. Повторите загрузку.";
  }

  if (payouts && PAYOUT_CONFLICTS.has(code)) return PAYOUT_CONFLICTS.get(code);
  if (status === 409) {
    return rights ? "Права или приглашение изменились. Обновите список перед новым действием."
      : payouts ? "Данные выплаты изменились. Откройте её в истории и подтвердите действие заново."
        : chat ? "Не удалось подтвердить отправку. Обновите диалог и проверьте сообщение."
          : "Данные изменились. Обновите их и проверьте действие.";
  }
  if (status === 400 || status === 422) {
    return rights ? readOnly
      ? "Проверьте имя, Telegram ID или выбранную группу."
      : "Проверьте выбранного пользователя или приглашение."
      : path === "/admin/payouts" ? "Проверьте даты и текст уведомления о выплате."
        : payouts ? "Проверьте данные выплаты и выбранных получателей."
          : chat ? "Проверьте текст сообщения, вложение или цитату."
            : campaign ? "Проверьте текст рассылки и получателей." : "Проверьте введённые данные.";
  }
  if (status === 404 || status === 410) {
    return rights ? "Запись больше недоступна. Обновите список прав и приглашений."
      : payouts ? "Выплата или получатель больше недоступны. Обновите историю выплат."
        : chat ? "Проверьте, доступны ли диалог, сообщение и цитата."
          : "Данные больше недоступны. Обновите список.";
  }
  if (status === 413) return "Файл слишком большой. Выберите файл меньшего размера.";
  if (status === 415) return "Формат файла не поддерживается. Выберите другой файл.";
  if (status === 429) return "Слишком много запросов. Подождите и повторите.";
  return readOnly ? "Не удалось загрузить данные. Повторите загрузку."
    : `Не удалось подтвердить действие. ${check}`;
}

async function api(path, options = {}) {
  if (!canUseApi()) {
    throw Object.assign(new Error(SESSION_ERROR), { status: 401 });
  }
  const initData = state.initData;
  const controller = new AbortController();
  const { responseType, timeoutMs, ...fetchOptions } = options;
  const externalSignal = options.signal;
  const method = options.method || "GET";
  const abortExternally = () => controller.abort();
  if (externalSignal?.aborted) abortExternally();
  else externalSignal?.addEventListener("abort", abortExternally, { once: true });
  const timeoutId = window.setTimeout(
    () => controller.abort("timeout"),
    timeoutMs ?? (options.body instanceof FormData ? 120000 : API_TIMEOUT_MS),
  );
  try {
    const response = await fetch(`/api${path}`, {
      ...fetchOptions,
      signal: controller.signal,
      headers: {
        ...(options.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
        ...(options.headers || {}),
        "X-Telegram-Init-Data": initData,
      },
    });
    if (!response.ok) {
      const { status } = response;
      const conversationList = method === "GET" && path.split("?")[0] === "/admin/conversations";
      const retryDelivery = method === "POST" && /^\/admin\/payouts\/\d+\/recipients\/\d+\/retry-delivery$/.test(path);
      const sendEndpoint = /^\/admin\/payouts\/\d+\/(send-selected(?:-v2)?|send-additional)$/.exec(path);
      const sendLengthCheck = status === 400 && method === "POST" && sendEndpoint?.[0] === path;
      const validationDetail = (status === 422 && (path === "/admin/payouts" || conversationList)) ||
        (status === 400 && retryDelivery) || sendLengthCheck;
      const detail = ([409, 410].includes(status) || validationDetail) && isJsonResponse(response)
        ? (await response.json().catch(() => null))?.detail
        : null;
      const code = [409, 410].includes(status)
        ? typeof detail === "string" ? detail : detail?.code ?? null : null;
      const retryMessage = retryDelivery && [400, 409].includes(status) ? RETRY_DELIVERY_ERRORS.get(detail) : null;
      const noticeLengthMessage = sendLengthCheck && payoutNoticeLengthMessage(detail);
      const error = new Error(retryMessage || noticeLengthMessage || requestErrorMessage(path, method, status, code));
      error.status = status;
      error.invalidCursor = conversationList && status === 422 && detail === "invalid cursor";
      error.conflictType = code;
      error.conflictPreview = detail?.preview;
      error.payoutCompatibilityRejected = status === 422 && Array.isArray(detail) &&
        detail.some((item) => item?.type === "extra_forbidden" &&
          item.loc?.length === 2 && item.loc[0] === "body" && item.loc[1] === "require_idempotency");
      if (state.initData === initData && (status === 401 ||
          (status === 403 && !path.startsWith("/admin/admin-")))) {
        clearAdminAccess(error.message);
      }
      throw error;
    }
    if (response.status === 204) return null;
    if (responseType === "blob") return await response.blob();
    if (isJsonResponse(response)) return await response.json();
    throw new Error("Unexpected API response");
  } catch (error) {
    if (externalSignal?.aborted) throw new DOMException("Запрос отменён.", "AbortError");
    if (error.status) throw error;
    throw new Error(requestErrorMessage(path, method));
  } finally {
    clearTimeout(timeoutId);
    externalSignal?.removeEventListener("abort", abortExternally);
  }
}

function setLoadingAndRender(key, value) {
  setLoading(key, value);
  if (key === "users") renderUsers();
  else if (key === "payouts") renderPayouts();
  else if (key === "recipients") renderSelectedPayoutView();
  else renderApp();
}

function renderSelectedPayoutView() {
  renderUsers();
  renderCurrentPayout();
  renderRecipients();
  renderPayouts();
  renderActionState();
}

function setErrorAndRender(message) {
  setError(message);
  renderApp();
}

function setToastAndRender(message) {
  setToast(message, "success");
  renderApp();
}

function logLoadError(scope, error) {
  console.error(`[topsbottg] ${scope}:`, error?.message || error);
}

function parseEventPayload(data) {
  try {
    return JSON.parse(data || "{}");
  } catch {
    return {};
  }
}

async function loadUsers({ reset = true, silent = false } = {}) {
  if (!canUseApi()) return;
  const requestId = ++state.usersRequestId;
  if (reset) {
    state.usersLoadError = null;
    state.usersOffset = 0;
    state.users = [];
    state.usersHasMore = false;
  }
  if (!silent) {
    setLoadingAndRender("users", true);
    clearError();
  }
  try {
    const params = new URLSearchParams();
    params.set("limit", String(state.usersLimit));
    params.set("offset", String(state.usersOffset));
    if (state.usersSearch.trim())
      params.set("search", state.usersSearch.trim());
    if (state.usersStudyGroupId)
      params.set("study_group_id", state.usersStudyGroupId);
    const page = await api(`/admin/users?${params.toString()}`);
    if (requestId !== state.usersRequestId) return;
    state.users = reset ? page.items : [...state.users, ...page.items];
    state.usersLoadError = null;
    state.usersHasMore = page.has_more;
    state.usersOffset = page.offset + page.items.length;
    if (!state.loading.users) renderUsers();
  } catch (error) {
    if (requestId === state.usersRequestId) {
      logLoadError("loadUsers", error);
      state.usersLoadError = error?.message || "Ошибка загрузки";
      renderUsers();
      if (!silent) {
        setError(error.message || "Не удалось загрузить пользователей");
        renderNotifications();
      }
    }
  } finally {
    if (requestId === state.usersRequestId && state.loading.users)
      setLoadingAndRender("users", false);
  }
}

async function loadStudyGroups() {
  if (!canUseApi()) return;
  const requestId = ++state.studyGroupsRequestId;
  try {
    const groups = await api("/admin/study-groups");
    if (requestId !== state.studyGroupsRequestId) return;
    state.studyGroups = Array.isArray(groups) ? groups : [];
    state.studyGroupsLoadError = null;
    renderAdminGroups();
  } catch (error) {
    if (requestId !== state.studyGroupsRequestId) return;
    logLoadError("loadStudyGroups", error);
    state.studyGroupsLoadError = "Не удалось загрузить список групп.";
  } finally {
    if (requestId === state.studyGroupsRequestId) renderUsers();
  }
}

async function loadPayouts({ silent = false, loadMore = false, resetHistory = false } = {}) {
  if (!canUseApi()) return;
  const initData = state.initData;
  const createIntent = state.payoutCreateIntent?.uncertain &&
    !state.payoutCreateIntent.historyChecked ? state.payoutCreateIntent : null;
  if (!resetHistory && payoutsRecovery) {
    if (!loadMore) return deferPayoutsRefresh(silent);
    // Defer cursor pagination until recovery has installed the new first page.
    await payoutsRecovery.promise;
    if (initData === state.initData && state.payoutsHasMore)
      return loadPayouts({ silent, loadMore });
    return;
  }
  const requestId = ++state.payoutsRequestId;
  archivedDuringRead.clear();
  const isCurrentRequest = () => requestId === state.payoutsRequestId && state.initData === initData;
  const limit = state.payoutsPageSize;
  const beforeId = loadMore ? Number(state.payouts.at(-1)?.id) : null;
  if (!silent) {
    setLoadingAndRender("payouts", true);
    clearError();
  }
  try {
    const cursor = Number.isInteger(beforeId) && beforeId > 0 ? `&before_id=${beforeId}` : "";
    let payouts = await api(`/admin/payouts?limit=${limit}${cursor}`);
    if (!isCurrentRequest()) return;
    // A GET that began before an archive event cannot turn an archived row active.
    const archived = new Map(state.payouts.filter((item) => item.archived_at).map((item) => [Number(item.id), item]));
    payouts = payouts.map((item) => (!item.archived_at && archived.get(Number(item.id))) || item);
    // A notification can also precede the very first appearance of the row.
    // Retry just the affected page, keeping the previous cursor.
    if (payouts.some((item) => !item.archived_at && archivedDuringRead.has(Number(item.id)))) {
      return await loadPayouts({ silent, loadMore, resetHistory });
    }
    state.payoutsLoadError = null;
    if (loadMore) {
      const byId = new Map(state.payouts.map((item) => [Number(item.id), item]));
      payouts.forEach((item) => byId.set(Number(item.id), item));
      state.payouts = [...byId.values()];
      state.payoutsHasMore = payouts.length === limit;
    } else {
      const ids = new Set(payouts.map((item) => Number(item.id)));
      const keepOlder = !resetHistory && payouts.length === limit && state.payouts.length > limit;
      state.payouts = [...payouts, ...(keepOlder
        ? state.payouts.filter((item) => !ids.has(Number(item.id)) &&
          Number(item.id) < Number(payouts.at(-1)?.id)) : [])];
      if (!keepOlder) state.payoutsHasMore = payouts.length === limit;
    }
    if (!loadMore && createIntent && state.payoutCreateIntent === createIntent) {
      createIntent.historyChecked = true;
      renderActionState();
    }
    if (!state.loading.payouts) renderPayouts();
  } catch (error) {
    if (isCurrentRequest()) {
      logLoadError("loadPayouts", error);
      state.payoutsLoadError = error?.message || "Ошибка загрузки";
      renderPayouts();
      if (!silent) setErrorAndRender(error.message || "Не удалось загрузить выплаты");
    }
  } finally {
    if (isCurrentRequest() && state.loading.payouts) setLoadingAndRender("payouts", false);
  }
}

export function upsertPayoutInList(payout) {
  if (!payout || payout.id == null) return;
  const payoutId = Number(payout.id);
  const index = state.payouts.findIndex((item) => Number(item.id) === payoutId);
  if (index >= 0) {
    if (state.payouts[index].archived_at && !payout.archived_at) return;
    state.payouts[index] = payout;
  } else {
    state.payouts.unshift(payout);
  }
}

async function readPayoutSnapshot(id, isCurrent = () => true, checkId = null) {
  const current = state.selectedPayoutDetail;
  const status = current?.payout?.status;
  const checkCard = checkId && Number(current?.payout?.id) === id &&
    ["sent", "partially_failed"].includes(status) && state.expandedRecipients.size === 1 &&
    state.expandedRecipients.has(checkId) && !state.recipientsLoadError &&
    !state.unconfirmedPaymentMarks.size && !Object.keys(state.recipientRefreshRequired).length;
  const query = checkCard ? `&check_recipient_id=${checkId}&check_status=${status}` : "";
  const detail = await api(`/admin/payouts/${id}?include_replies=false${query}`);
  if (!isCurrent()) return null;
  if (detail?.checked_recipient) {
    const row = detail.checked_recipient;
    if (!checkCard || row.id !== checkId || detail.payout_id !== id || detail.status !== status ||
        current !== state.selectedPayoutDetail || !Number.isInteger(row.payment_snapshot_version) ||
        !Object.hasOwn(row, "payment_profile_snapshot")) throw new Error("Снимок недоступен.");
    return { checked: row };
  }
  const recipients = Array.isArray(detail?.recipients)
    ? detail.recipients
    : await api(`/admin/payouts/${id}/recipients`);
  if (Number(detail?.payout?.id) !== id || !Array.isArray(recipients)) {
    throw new Error("Состав выплаты недоступен.");
  }
  return { detail, recipients };
}

export function prunePayoutSelection(id, memberIds) {
  const saved = state.selectedUsersByPayout.get(id);
  if (saved) {
    for (const userId of memberIds) saved.delete(userId);
  }
  if (Number(state.selectedPayoutId) !== id) return;
  let changed = false;
  for (const userId of memberIds) {
    if (state.selectedUsers.delete(userId)) changed = true;
  }
  if (changed) savePayoutSelection();
}

export function applySelectedPayoutSnapshot(detail, recipients) {
  const payout = detail.payout;
  const id = Number(payout.id);
  if (!payout.archived_at && state.payouts.some((item) => Number(item.id) === id && item.archived_at)) return;
  state.selectedPayoutDetail = detail;
  state.recipientsLoadError = null;
  const previous = new Map(state.recipients.map((recipient) => [Number(recipient.id), recipient]));
  state.recipients = recipients;
  if (payout.status !== "draft") prunePayoutSelection(id, payoutMemberIds(recipients));
  for (const recipient of recipients) {
    const recipientId = Number(recipient.id);
    const old = previous.get(recipientId);
    if (old?.payment_snapshot_version != null && old.payment_snapshot_version !== recipient.payment_snapshot_version &&
        recipient.status === "payment_received" && state.expandedRecipients.has(recipientId)) {
      state.recipientSnapshotChecks.set(recipientId, recipient.payment_snapshot_version);
    }
    if (recipient.status !== "payment_received") state.recipientSnapshotChecks.delete(recipientId);
    delete state.recipientRefreshRequired[recipientId];
    if (recipient.status === "paid") state.unconfirmedPaymentMarks.delete(recipientId);
  }
  upsertPayoutInList(payout);
}

async function refreshSelectedPayout({ checkId = null, silent = false, clearMissing = true, isSuperseded = () => false } = {}) {
  const payoutId = Number(state.selectedPayoutId);
  const initData = state.initData;
  if (!payoutId || !initData) return false;

  const requestId = ++state.selectedPayoutRequestId;
  const isCurrentRequest = () =>
    requestId === state.selectedPayoutRequestId &&
    Number(state.selectedPayoutId) === payoutId &&
    state.initData === initData;
  setLoadingAndRender("recipients", true);
  try {
    const snapshot = await readPayoutSnapshot(payoutId, isCurrentRequest, checkId);
    if (!snapshot || !isCurrentRequest() || isSuperseded()) return false;
    if (snapshot.checked) {
      const row = state.recipients.find((item) => Number(item.id) === checkId);
      if (!row || row.status !== "payment_received") throw new Error("Снимок недоступен.");
      const version = snapshot.checked.payment_snapshot_version;
      if (row.payment_snapshot_version !== version) state.recipientSnapshotChecks.set(checkId, version);
      row.payment_snapshot_version = version;
      row.payment_profile_snapshot = snapshot.checked.payment_profile_snapshot;
    } else applySelectedPayoutSnapshot(snapshot.detail, snapshot.recipients);
    return true;
  } catch (error) {
    if (!isCurrentRequest()) return false;
    if (clearMissing && error?.status === 404) {
      removePayoutFromHistory(payoutId);
      return false;
    }
    if (!state.selectedPayoutDetail) state.recipients = [];
    logLoadError("refreshSelectedPayout", error);
    state.recipientsLoadError = error?.message || "Ошибка загрузки";
    if (!silent)
      setErrorAndRender(error.message || "Не удалось обновить выплату");
    return false;
  } finally {
    if (isCurrentRequest() && !isSuperseded()) setLoadingAndRender("recipients", false);
  }
}

export async function reconcileAdditionalPayout(id, initData) {
  if (state.initData !== initData) return null;
  if (Number(state.selectedPayoutId) === id) {
    const refreshed = await refreshSelectedPayout({ silent: true });
    if (refreshed && Number(state.selectedPayoutId) === id && state.initData === initData) {
      return payoutMemberIds();
    }
    if (Number(state.selectedPayoutId) === id || state.initData !== initData) return null;
  }
  const { detail, recipients } = await readPayoutSnapshot(id);
  if (state.initData !== initData) return null;
  const members = payoutMemberIds(recipients);
  if (detail.payout.status !== "draft") prunePayoutSelection(id, members);
  return members;
}

function clearAdminAccess(message) {
  const active = document.activeElement;
  const sendActionWasFocused = state.activeMobileView === "users" && active?.matches('[data-action="send-payout"]');
  previousList = null;
  archivedDuringRead.clear();
  state.initData = "";
  state.lastCopiedRecipientSnapshot = null;
  clearConfirmation();
  disableAdminControls();
  ++state.usersRequestId;
  ++state.payoutsRequestId;
  payoutsRefreshPromise = null;
  payoutsRecovery = null;
  ++state.studyGroupsRequestId;
  state.users = [];
  state.usersHasMore = false;
  clearTimeout(state.searchTimer);
  state.searchTimer = null;
  state.usersSearch = "";
  syncFilterInputs();
  state.payouts = [];
  state.payoutsHasMore = false;
  state.payoutCreateIntent = null;
  state.pendingPayoutSends.clear();
  state.payoutCreateCompleted = false;
  state.deferredPayoutNotices.clear();
  state.composer = { periodStart: "", periodEnd: "", messageBefore: "", messageAfter: "" };
  syncComposerFields();
  $("create-success")?.replaceChildren();
  $("create-success")?.classList.add("hidden");
  state.studyGroups = [];
  state.recipientRefreshRequired = {};
  state.unconfirmedPaymentMarks.clear();
  state.loading.users = false;
  state.loading.payouts = false;
  stopAdminEvents();
  inboxModule?.disableInboxAccess();
  setError(message);
  clearPayoutSelection();
  // The selected payout no longer exists in the UI. Keep focus in its screen navigation.
  if (sendActionWasFocused && active.closest(".hidden, [hidden]") &&
      [active, document.body].includes(document.activeElement)) {
    document.querySelector('[data-mobile-view="users"]').focus();
  }
}

function removePayoutFromHistory(id) {
  state.pendingPayoutSends.delete(id);
  state.deferredPayoutNotices.delete(id);
  state.payouts = state.payouts.filter((item) => Number(item.id) !== id);
  if (Number(state.selectedPayoutId) === id) clearPayoutSelection();
}

export function clearPayoutSelection() {
  previousList = null;
  const payoutId = Number(state.selectedPayoutId);
  if (payoutId && state.initData) clearError();
  const payoutIds = new Set([...state.selectedUsersByPayout.keys(), ...(payoutId ? [payoutId] : [])]);
  for (const id of payoutIds)
    state.selectionGenerationByPayout.set(id, (state.selectionGenerationByPayout.get(id) || 0) + 1);
  state.selectedPayoutRequestId += 1;
  ++state.payoutSelectionRevision;
  state.selectedPayoutId = null;
  state.selectedPayoutDetail = null;
  state.recipients = [];
  state.recipientsLoadError = null;
  state.selectedUsers.clear();
  state.selectedUsersByPayout.clear();
  state.expandedRecipients.clear();
  state.recipientOperationError = {};
  state.recipientSnapshotChecks.clear();
  state.loading.recipients = false;
  renderApp();
}

export function scheduleSelectedPayoutRefresh({ checkId = null, silent = true, repeatIfBusy = true } = {}) {
  if (!state.initData || !state.selectedPayoutId) return Promise.resolve();
  const payoutId = Number(state.selectedPayoutId);
  const existing = selectedRefreshPromises.get(payoutId);
  if (
    existing &&
    existing.requestId === state.selectedPayoutRequestId
  ) {
    existing.repeatRequested ||= repeatIfBusy || Boolean(existing.checkId && existing.checkId !== checkId);
    return existing.promise;
  }

  const entry = {
    checkId,
    requestId: null,
    repeatRequested: false,
    promise: null,
  };
  const request = refreshSelectedPayout({ checkId, silent, isSuperseded: () => entry.repeatRequested });
  entry.requestId = state.selectedPayoutRequestId;
  entry.promise = request
    .then((loaded) => {
      if (
        entry.repeatRequested &&
        entry.requestId === state.selectedPayoutRequestId &&
        Number(state.selectedPayoutId) === payoutId
      ) {
        if (selectedRefreshPromises.get(payoutId) === entry)
          selectedRefreshPromises.delete(payoutId);
        return scheduleSelectedPayoutRefresh({ silent });
      }
      return loaded;
    })
    .finally(() => {
      if (selectedRefreshPromises.get(payoutId) === entry)
        selectedRefreshPromises.delete(payoutId);
    });
  selectedRefreshPromises.set(payoutId, entry);
  return entry.promise;
}

function deferPayoutsRefresh(silent) {
  const recovery = payoutsRecovery;
  if (!recovery.repeatRequested) {
    // An update landed after this GET started. Discard its snapshot and fetch again.
    ++state.payoutsRequestId;
    recovery.repeatRequested = true;
  }
  recovery.silent &&= silent;
  return recovery.promise;
}

async function recoverPayoutsHistory(recovery) {
  try {
    do {
      recovery.repeatRequested = false;
      await loadPayouts({ silent: recovery.silent, resetHistory: true });
    } while (payoutsRecovery === recovery && state.initData === recovery.initData && recovery.repeatRequested);
  } finally {
    if (payoutsRecovery === recovery) payoutsRecovery = null;
  }
}

export function schedulePayoutsRefresh({ silent = true, resetHistory = false, refreshAfterRecovery = false } = {}) {
  if (!state.initData) return Promise.resolve();
  if (resetHistory) {
    const recovery = { initData: state.initData, repeatRequested: false, silent, promise: null };
    payoutsRecovery = recovery;
    payoutsRefreshPromise = null;
    recovery.promise = recoverPayoutsHistory(recovery);
    return recovery.promise;
  }
  if (payoutsRecovery) return refreshAfterRecovery ? deferPayoutsRefresh(silent) : payoutsRecovery.promise;
  if (!payoutsRefreshPromise) {
    const refresh = loadPayouts({ silent }).finally(() => {
      if (payoutsRefreshPromise === refresh) payoutsRefreshPromise = null;
    });
    payoutsRefreshPromise = refresh;
  }
  return payoutsRefreshPromise;
}

export function scheduleAdminStateRefresh({
  selected = true,
  payouts = true,
  silent = true,
} = {}) {
  const tasks = [];
  if (selected) tasks.push(scheduleSelectedPayoutRefresh({ silent }));
  if (payouts) tasks.push(schedulePayoutsRefresh({ silent }));
  return Promise.allSettled(tasks);
}

export async function createEventsToken() {
  return api("/admin/events-token", { method: "POST" });
}

export function stopAdminEvents({ resetRecovery = true } = {}) {
  ++adminEventsGeneration;
  if (adminEventsRetryTimer !== null) {
    clearTimeout(adminEventsRetryTimer);
    adminEventsRetryTimer = null;
  }
  if (adminEventsSource) {
    adminEventsSource.close();
    adminEventsSource = null;
  }
  if (resetRecovery) {
    adminEventsDesired = false;
    adminEventsReconnectAttempts = 0;
  }
  adminEventsStartPromise = null;
}

function scheduleAdminEventsRetry() {
  if (!adminEventsDesired || !canUseApi() || adminEventsRetryTimer !== null) return;
  const delay = Math.min(30000, 500 * 2 ** Math.min(adminEventsReconnectAttempts++, 6));
  adminEventsRetryTimer = window.setTimeout(() => {
    adminEventsRetryTimer = null;
    if (adminEventsDesired) void startAdminEvents(true);
  }, delay);
}

async function refreshArchivedHistoryRow(payoutId) {
  const initData = state.initData;
  try {
    const payout = await api(`/admin/payouts/${payoutId}/summary`);
    if (initData === state.initData && Number(payout?.id) === payoutId && payout.archived_at &&
        state.payouts.some((item) => Number(item.id) === payoutId)) {
      upsertPayoutInList(payout);
      renderPayouts();
    }
  } catch (error) {
    if (initData !== state.initData) return;
    if (error?.status === 404) removePayoutFromHistory(payoutId);
    else state.payoutsLoadError = "Не удалось обновить архив.";
    renderPayouts();
  }
}

export function handleAdminEvent(type, payload = {}) {
  if (type === "ping" || !state.initData) return;
  if (type === "directory_changed") {
    invalidateDirectory();
    return;
  }
  if (type === "chat.changed") {
    void inboxModule?.refreshInboxFromEvent(payload.conversation_id);
    return;
  }
  if (type === "users_changed") {
    void loadUsers({ reset: true, silent: true });
    void loadStudyGroups();
    return;
  }
  if (previousList && type.startsWith("payout") &&
      (!payload.payout_id || previousList.id === Number(payload.payout_id))) previousList = null;
  if (payload.reason === "archive_payout" && payload.payout_id) {
    const id = Number(payload.payout_id);
    archivedDuringRead.add(id);
    if (type !== "payout_changed") return;
    const initData = state.initData;
    const reconcile = () => {
      if (initData === state.initData && state.payouts.some((item) => Number(item.id) === id && !item.archived_at))
        void refreshArchivedHistoryRow(id);
    };
    if (id === Number(state.selectedPayoutId)) void scheduleSelectedPayoutRefresh().then(reconcile);
    else reconcile();
    return;
  }
  if (payload.reason === "delete_payout" && payload.payout_id) {
    removePayoutFromHistory(Number(payload.payout_id));
    if (payoutsRecovery && type !== "payouts_changed") void deferPayoutsRefresh(true);
  }
  if (type === "payouts_changed") {
    void schedulePayoutsRefresh({ silent: true, refreshAfterRecovery: true });
    return;
  }
  if (
    ["payout_changed", "payout_recipients_changed"].includes(type) &&
    payload.payout_id && Number(payload.payout_id) !== Number(state.selectedPayoutId) &&
    state.selectedUsersByPayout.get(Number(payload.payout_id))?.size
  ) {
    const id = Number(payload.payout_id);
    void reconcileAdditionalPayout(id, state.initData).catch(() => {});
  }
  if (type === "payout_changed") {
    if (payload.payout_id && Number(payload.payout_id) === Number(state.selectedPayoutId)) {
      void scheduleAdminStateRefresh({ selected: true, payouts: true, silent: true });
    } else {
      void schedulePayoutsRefresh({ silent: true });
    }
    return;
  }
  if (type === "payout_recipients_changed") {
    if (payload.payout_id && Number(payload.payout_id) === Number(state.selectedPayoutId)) {
      void scheduleAdminStateRefresh({ selected: true, payouts: true, silent: true });
    } else {
      void schedulePayoutsRefresh({ silent: true });
    }
  }
}

function showAdminEventsWarning() {
  // Leave the active message on its own timer. A later retry can report an ongoing outage.
  if (adminEventsWarningShown || state.notification) return;
  adminEventsWarningShown = true;
  setToast("Realtime обновление временно недоступно.", "warning");
  renderApp();
}

export function interruptPaymentStream() {
  previousList = null;
  state.paymentStreamInterrupted = true;
  if (state.expandedRecipients.size) renderRecipients();
}

function handleAdminEventsError(source, openedAt) {
  if (source !== adminEventsSource) return;
  if (openedAt && Date.now() - openedAt > 15000) adminEventsReconnectAttempts = 0;
  stopAdminEvents({ resetRecovery: false });
  markDirectoryStale();
  interruptPaymentStream();
  showAdminEventsWarning();
  scheduleAdminEventsRetry();
}

export async function startAdminEvents(retryTokenRefresh = false) {
  if (!state.initData || !canUseApi()) return null;
  adminEventsDesired = true;
  if (adminEventsSource && adminEventsSource.readyState !== EventSource.CLOSED)
    return adminEventsSource;
  if (adminEventsStartPromise) return adminEventsStartPromise;
  if (adminEventsRetryTimer !== null) {
    clearTimeout(adminEventsRetryTimer);
    adminEventsRetryTimer = null;
  }
  const generation = adminEventsGeneration;
  const initData = state.initData;
  const isCurrentAttempt = () =>
    generation === adminEventsGeneration && adminEventsDesired && state.initData === initData;
  adminEventsStartPromise = (async () => {
    try {
      await createEventsToken();
      if (!isCurrentAttempt()) return null;
      if (adminEventsSource && adminEventsSource.readyState !== EventSource.CLOSED)
        return adminEventsSource;
      const source = new EventSource("/api/admin/events");
      adminEventsSource = source;
      let openedAt = null;
      source.addEventListener("open", () => {
        if (source !== adminEventsSource) return;
        const reopened = openedAt !== null || retryTokenRefresh;
        openedAt = Date.now();
        adminEventsWarningShown = false;
        if (reopened) void inboxModule?.refreshInboxFromEvent(null, { reconnect: true });
        if (reopened) invalidateDirectory();
        const recover = retryTokenRefresh || state.paymentStreamInterrupted;
        state.paymentStreamInterrupted = false;
        if (recover) {
          // A slot switch or listener disconnect can drop notifications.
          void scheduleSelectedPayoutRefresh({ silent: true });
          void schedulePayoutsRefresh({ silent: true, resetHistory: true });
          void loadUsers({ reset: true, silent: true });
          void loadStudyGroups();
        }
      });
      source.addEventListener("directory_changed", () => {
        if (source === adminEventsSource) invalidateDirectory();
      });
      // A change can commit between the initial HTTP snapshot and the SSE subscription.
      if (!retryTokenRefresh) source.addEventListener("ping", () => {
        if (source === adminEventsSource) invalidateDirectory();
      }, { once: true });
      source.addEventListener("chat.changed", (event) =>
        handleAdminEvent("chat.changed", parseEventPayload(event.data)),
      );
      source.addEventListener("users_changed", (event) =>
        handleAdminEvent("users_changed", parseEventPayload(event.data)),
      );
      source.addEventListener("payouts_changed", (event) =>
        handleAdminEvent("payouts_changed", parseEventPayload(event.data)),
      );
      source.addEventListener("payout_changed", (event) =>
        handleAdminEvent("payout_changed", parseEventPayload(event.data)),
      );
      source.addEventListener("payout_recipients_changed", (event) =>
        handleAdminEvent("payout_recipients_changed", parseEventPayload(event.data)),
      );
      source.onerror = () => handleAdminEventsError(source, openedAt);
      return source;
    } catch (error) {
      if (!isCurrentAttempt()) return null;
      if (error?.status === 401 || error?.status === 403) {
        clearAdminAccess(error.message);
        return null;
      }
      stopAdminEvents({ resetRecovery: false });
      markDirectoryStale();
      interruptPaymentStream();
      if (retryTokenRefresh) showAdminEventsWarning();
      scheduleAdminEventsRetry();
      return null;
    } finally {
      if (generation === adminEventsGeneration) adminEventsStartPromise = null;
    }
  })();
  return adminEventsStartPromise;
}

async function selectPayout(id, { requireSuccessfulLoad = false } = {}) {
  if (!canUseApi()) return false;
  const nextId = Number(id);
  const previous = requireSuccessfulLoad
    ? {
        payoutId: state.selectedPayoutId,
        expandedRecipients: new Set(state.expandedRecipients),
      }
    : null;
  const changed = Number(state.selectedPayoutId) !== nextId;
  if (!changed && Number(state.selectedPayoutDetail?.payout?.id) === nextId &&
      !state.loading.recipients && !state.recipientsLoadError) return true;
  if (changed) {
    clearError();
    ++state.payoutSelectionRevision;
    if (state.selectedPayoutId)
      state.selectedUsersByPayout.set(
        Number(state.selectedPayoutId),
        new Set(state.selectedUsers),
      );
    state.selectedUsers.clear();
    state.selectedUsersByPayout
      .get(nextId)
      ?.forEach((userId) => state.selectedUsers.add(userId));
    const preview = previousList;
    const payout = state.selectedPayoutDetail?.payout;
    previousList = !requireSuccessfulLoad && payout && !state.loading.recipients &&
        !state.recipientsLoadError && !state.paymentStreamInterrupted && state.recipients.length <= 500
      ? {
          id: Number(payout.id), payout, at: performance.now(),
          rows: state.recipients.map(({ id, user_id, full_name, status }) => ({ id, user_id, full_name, status })),
        } : null;
    state.selectedPayoutDetail = null;
    state.recipientsLoadError = null;
    state.recipients = !requireSuccessfulLoad && preview?.id === nextId &&
        performance.now() - preview.at < 30000 && state.payouts.includes(preview.payout)
      ? preview.rows : [];
    state.expandedRecipients.clear();
  }
  state.selectedPayoutId = nextId;
  const refresh = changed || requireSuccessfulLoad
    ? refreshSelectedPayout({ silent: requireSuccessfulLoad, clearMissing: !requireSuccessfulLoad })
    : scheduleSelectedPayoutRefresh({ repeatIfBusy: false });
  const requestId = state.selectedPayoutRequestId;
  const loaded = await refresh;
  const loadedForTarget =
    loaded &&
    Number(state.selectedPayoutDetail?.payout?.id) === nextId;
  if (
    requireSuccessfulLoad &&
    !loadedForTarget &&
    Number(state.selectedPayoutId) === nextId &&
    state.selectedPayoutRequestId === requestId
  ) {
    ++state.payoutSelectionRevision;
    state.selectedPayoutId = previous.payoutId;
    state.selectedUsers.clear();
    state.selectedUsersByPayout.get(Number(previous.payoutId))
      ?.forEach((userId) => state.selectedUsers.add(userId));
    state.selectedPayoutDetail = null;
    state.recipients = [];
    state.recipientsLoadError = null;
    state.expandedRecipients.clear();
    previous.expandedRecipients.forEach((recipientId) =>
      state.expandedRecipients.add(recipientId),
    );
    // A background event can change membership while the other payout is loading.
    if (previous.payoutId) void refreshSelectedPayout({ silent: true });
    renderApp();
    return false;
  }
  renderApp();
  return loadedForTarget;
}

export async function retryRecipient(payoutId, id, retryCount, selectionRevision) {
  const initData = state.initData;
  const isCurrentSelection = () => Number(state.selectedPayoutId) === payoutId &&
    state.payoutSelectionRevision === selectionRevision && state.initData === initData;
  const recipient = state.recipients.find((item) => Number(item.id) === id);
  const payout = state.selectedPayoutDetail?.payout;
  if (!canUseApi() || !isCurrentSelection() || state.loading.retryRecipient ||
      state.recipientsLoadError ||
      Number(payout?.id) !== payoutId || !canRetryRecipient(recipient, payout.status) ||
      recipient.delivery_retry_count !== retryCount) return;

  setLoadingAndRender("retryRecipient", true);
  try {
    let postError;
    try {
      await api(`/admin/payouts/${payoutId}/recipients/${id}/retry-delivery`, {
        method: "POST",
        body: JSON.stringify({ expected_retry_count: retryCount }),
      });
    } catch (error) {
      postError = error;
    }
    if (!isCurrentSelection()) return;
    const verification = refreshSelectedPayout({ silent: true });
    const verificationId = state.selectedPayoutRequestId;
    const refreshed = await verification;
    if (!isCurrentSelection() || state.selectedPayoutRequestId !== verificationId) return;
    const latest = state.recipients.find((item) => Number(item.id) === id);
    if (!postError) {
      setToast(refreshed ? "Повтор поставлен в очередь." : "Повтор поставлен в очередь. Обновите список получателей.",
        refreshed ? "success" : "warning");
    } else if (refreshed && latest?.delivery_retry_count > retryCount) {
      setToast("Статус доставки и число повторов обновлены.", "warning");
    } else {
      const message = postError.status === 404
        ? "Повтор доставки недоступен. Проверьте выплату."
        : !isUnconfirmedWrite(postError)
          ? postError.message
          : "Ответ на запрос повтора не получен.";
      setToast(refreshed ? message : `${message} Обновите список получателей.`, "warning");
    }
  } finally {
    setLoadingAndRender("retryRecipient", false);
  }
}

async function markPaid(recipientId, expectedSnapshotVersion, expectedPayoutId) {
  if (!canUseApi() || !state.selectedPayoutId || markPaidInFlight ||
      state.loading.recipients || state.recipientsLoadError) return;
  const initData = state.initData;
  const currentPayout = state.selectedPayoutDetail?.payout;
  if (
    Number(state.selectedPayoutId) !== Number(expectedPayoutId) ||
    Number(currentPayout?.id) !== Number(expectedPayoutId)
  ) return;
  if (["completed", "cancelled"].includes(currentPayout.status)) {
    setToast(
      currentPayout.status === "completed"
        ? "Выплата закрыта. Отметка оплаты недоступна."
        : "Выплата отменена. Отметка оплаты недоступна.",
      "warning",
    );
    renderApp();
    return;
  }
  const recipient = state.recipients.find((item) => Number(item.id) === Number(recipientId));
  if (currentPayout.status === "draft" || recipient?.status !== "payment_received") return;
  const payoutId = Number(state.selectedPayoutId);
  const payoutRequestId = state.selectedPayoutRequestId;
  const id = Number(recipientId);
  const transferConflict = "Реквизиты изменились. Сверьте уже выполненный перевод с реквизитами этой выплаты. Не переводите повторно.";
  const isCurrentPayout = () => Number(state.selectedPayoutId) === payoutId && state.selectedPayoutRequestId === payoutRequestId;
  const isSelectedPayout = () => Number(state.selectedPayoutId) === payoutId;
  if (Number(recipient.payment_snapshot_version || 0) !== expectedSnapshotVersion) {
    state.recipientOperationError[id] = transferConflict;
    renderApp();
    return;
  }
  if (state.paymentStreamInterrupted || state.recipientRefreshRequired[id]) return;
  markPaidInFlight = true;
  setLoadingAndRender("markPaid", true);
  state.loadingRecipientId = id;
  renderApp();
  try {
    await api(
      `/admin/payouts/${payoutId}/recipients/${id}/mark-paid`,
      {
        method: "POST",
        body: JSON.stringify({ expected_snapshot_version: expectedSnapshotVersion }),
      },
    );
    if (state.initData !== initData) return;
    state.unconfirmedPaymentMarks.delete(id);
    if (isCurrentPayout()) {
      delete state.recipientOperationError[id];
      setToastAndRender(`Оплата получателя в выплате #${payoutId} отмечена.`);
      await refreshSelectedPayout();
    } else {
      setToast(
        `Оплата получателя в выплате #${payoutId} отмечена.`,
        "success",
      );
      renderApp();
    }
    await schedulePayoutsRefresh({ silent: true });
  } catch (error) {
    if (state.initData !== initData) return;
    if (isUnconfirmedWrite(error)) {
      const message = PAYMENT_MARK_UNCONFIRMED;
      if (!isSelectedPayout() || !state.recipients.some((item) =>
        Number(item.id) === id && item.status === "paid")) {
        state.unconfirmedPaymentMarks.add(id);
      }
      if (isSelectedPayout()) {
        state.recipientRefreshRequired[id] = true;
        state.expandedRecipients.add(id);
        const verification = refreshSelectedPayout({ silent: true });
        const verificationId = state.selectedPayoutRequestId;
        const refreshed = await verification;
        if (state.initData !== initData || !isSelectedPayout() ||
            state.selectedPayoutRequestId !== verificationId) return;
        const paid = refreshed && state.recipients.some((item) =>
          Number(item.id) === id && item.status === "paid");
        if (paid) {
          delete state.recipientOperationError[id];
          setToastAndRender("Статус обновлён. Получатель отмечен выплаченным.");
        } else {
          setErrorAndRender(message);
        }
      } else {
        setToast(`Не удалось подтвердить отметку оплаты в выплате #${payoutId}. ${message}`, "warning");
        renderApp();
      }
      void schedulePayoutsRefresh({ silent: true });
      return;
    }
    const message = error.message;
    if (error?.status === 409) {
      const payoutClosed = ["payout_closed", "payout_cancelled"].includes(error?.conflictType);
      if (isSelectedPayout() && payoutClosed) {
        state.recipientRefreshRequired[id] = true;
        state.recipientOperationError[id] = message;
        renderApp();
        const verification = refreshSelectedPayout();
        const verificationId = state.selectedPayoutRequestId;
        const refreshed = await verification;
        if (!refreshed && state.initData === initData && isSelectedPayout() &&
            state.selectedPayoutRequestId === verificationId) {
          state.recipientOperationError[id] = `${message} Не удалось обновить выплату. Повторите загрузку данных.`;
          renderApp();
        }
      } else if (payoutClosed) {
        setToast(`Выплата #${payoutId}: ${message}`, "warning");
        renderApp();
      } else if (isSelectedPayout()) {
        state.recipientRefreshRequired[id] = true;
        state.expandedRecipients.add(id);
        state.recipientOperationError[id] = transferConflict;
        renderApp();
        const verification = refreshSelectedPayout();
        const verificationId = state.selectedPayoutRequestId;
        const refreshed = await verification;
        if (!refreshed && state.initData === initData && isSelectedPayout() &&
            state.selectedPayoutRequestId === verificationId) {
          state.recipientRefreshRequired[id] = true;
          state.recipientOperationError[id] = `${transferConflict} Не удалось загрузить актуальные реквизиты. Обновите выплату.`;
          renderApp();
        }
      } else {
        setToast(`Выплата #${payoutId}. ${transferConflict}`, "warning");
        renderApp();
      }
    } else if (isCurrentPayout()) {
      state.recipientOperationError[id] = message;
      setErrorAndRender(message || "Не удалось обновить статус");
    } else {
      setToast(
        `Не удалось отметить оплату в выплате #${payoutId}: ${message}`,
        "error",
      );
      renderApp();
    }
  } finally {
    markPaidInFlight = false;
    state.loadingRecipientId = null;
    setLoadingAndRender("markPaid", false);
    renderApp();
  }
}

export {
  api,
  renderCreatePayout as createPayout,
  loadPayouts,
  loadStudyGroups,
  loadUsers,
  markPaid,
  refreshSelectedPayout,
  selectPayout,
  renderSendPayout as sendPayout,
};
