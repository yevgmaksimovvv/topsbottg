import { clearConfirmation } from "./confirmation-dialog.js";
import { API_TIMEOUT_MS } from "./constants.js";
import {
  state,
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
import { disableInboxAccess, refreshInboxFromEvent } from "./inbox.js";
import { canRetryRecipient, renderRecipients } from "./render-recipients.js";
import {
  createPayout as renderCreatePayout,
  sendPayout as renderSendPayout,
} from "./render-payouts.js";

const TEMPORARY_BACKEND_ERROR =
  "Backend временно недоступен. Проверьте сервер приложения.";
const AUTH_REQUIRED_ERROR = "Требуется вход через Telegram.";
const FORBIDDEN_ERROR = "Недостаточно прав администратора.";

let adminEventsSource = null;
let adminEventsStartPromise = null;
let adminEventsRetryTimer = null;
let adminEventsReconnectAttempts = 0;
let adminEventsGeneration = 0;
let adminEventsDesired = false;
let adminEventsWarningShown = false;
const selectedRefreshPromises = new Map();
let payoutsRefreshPromise = null;
let payoutsRecovery = null;
let markPaidInFlight = false;

function isJsonResponse(response) {
  const contentType = response.headers.get("content-type") || "";
  return contentType.includes("application/json");
}

function isHtmlText(text, contentType = "") {
  const trimmed = text.trimStart();
  return (
    contentType.includes("text/html") ||
    trimmed.startsWith("<!doctype html") ||
    trimmed.startsWith("<html")
  );
}

function safeDetailMessage(detail) {
  if (typeof detail === "string") return detail.trim();
  if (Array.isArray(detail)) {
    return detail
      .map((item) => (typeof item === "string" ? item.trim() : ""))
      .filter(Boolean)
      .join(" ");
  }
  if (detail && typeof detail === "object") return JSON.stringify(detail);
  return "";
}

async function readErrorMessage(response) {
  const contentType = response.headers.get("content-type") || "";
  if (
    response.status === 502 ||
    response.status === 503 ||
    response.status === 504
  ) {
    return TEMPORARY_BACKEND_ERROR;
  }
  if (response.status === 401) return AUTH_REQUIRED_ERROR;
  if (response.status === 403) return FORBIDDEN_ERROR;
  if (response.status === 409) {
    if (isJsonResponse(response)) {
      try {
        const detail = (await response.json())?.detail;
        if (detail === "payout_create_key_conflict") return "Этот запрос уже использован для других данных. Проверьте историю выплат.";
        if (detail === "payout_closed") return "Выплата закрыта. Отметка оплаты недоступна.";
        if (detail === "payout_cancelled") return "Выплата отменена. Отметка оплаты недоступна.";
        if (detail === "payout_sending") return "Дождитесь завершения рассылки, чтобы скрыть выплату.";
        if (detail === "payout_status_changed") return "Статус выплаты изменился. Проверьте её в истории и подтвердите действие заново.";
        if (detail?.code === "payout_recipient_set_changed") return "Состав получателей изменился.";
        if (detail?.code === "payout_recipients_unregistered") return "Проверьте регистрацию получателей.";
        if (detail && detail !== "payment_details_changed")
          return safeDetailMessage(detail);
      } catch {
        // Fall back to the snapshot conflict message.
      }
    }
    return "Реквизиты изменились. Проверьте актуальные данные перед подтверждением оплаты.";
  }
  if (isJsonResponse(response)) {
    try {
      const data = await response.json();
      if (data?.detail === "payout_create_hidden") return "Созданная ранее выплата скрыта.";
      const detail = safeDetailMessage(data?.detail);
      if (detail) return detail;
      return "Запрос не выполнен.";
    } catch {
      return "Запрос не выполнен.";
    }
  }
  try {
    const text = await response.text();
    if (isHtmlText(text, contentType)) {
      return response.status >= 500
        ? TEMPORARY_BACKEND_ERROR
        : "Сервер вернул некорректный ответ.";
    }
    const trimmed = text.trim();
    return trimmed || "Запрос не выполнен.";
  } catch {
    return "Запрос не выполнен.";
  }
}

async function api(path, options = {}) {
  if (!canUseApi()) {
    throw new Error("Нет доступа к данным");
  }
  const initData = state.initData;
  const controller = new AbortController();
  const { responseType, timeoutMs, ...fetchOptions } = options;
  const externalSignal = options.signal;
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
      const detail = response.status === 409 && isJsonResponse(response)
        ? (await response.clone().json().catch(() => null))?.detail
        : null;
      const error = new Error(await readErrorMessage(response));
      error.status = response.status;
      error.conflictType = typeof detail === "string" ? detail : detail?.code ?? null;
      error.conflictPreview = detail?.preview;
      if (path.startsWith("/admin/payouts") && [401, 403].includes(error.status) && state.initData === initData) {
        clearPayoutAccess(error.message);
      }
      throw error;
    }
    if (response.status === 204) return null;
    if (responseType === "blob") return response.blob();
    if (isJsonResponse(response)) return response.json();
    return response.text();
  } catch (error) {
    if (externalSignal?.aborted) throw new DOMException("Запрос отменён.", "AbortError");
    if (error?.name === "AbortError" || error === "timeout") {
      throw new Error("Запрос превысил время ожидания.");
    }
    const wrapped = new Error(error?.message || "Request failed.");
    wrapped.status = error?.status;
    wrapped.conflictType = error?.conflictType;
    wrapped.conflictPreview = error?.conflictPreview;
    throw wrapped;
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
    renderUsers();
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
  if (!resetHistory && payoutsRecovery) {
    if (!loadMore) return deferPayoutsRefresh(silent);
    // Defer cursor pagination until recovery has installed the new first page.
    await payoutsRecovery.promise;
    if (initData === state.initData && state.payoutsHasMore)
      return loadPayouts({ silent, loadMore });
    return;
  }
  const requestId = ++state.payoutsRequestId;
  const isCurrentRequest = () => requestId === state.payoutsRequestId && state.initData === initData;
  const limit = state.payoutsPageSize;
  const beforeId = loadMore ? Number(state.payouts.at(-1)?.id) : null;
  if (!silent) {
    setLoadingAndRender("payouts", true);
    clearError();
  }
  try {
    const cursor = Number.isInteger(beforeId) && beforeId > 0 ? `&before_id=${beforeId}` : "";
    const payouts = await api(`/admin/payouts?limit=${limit}${cursor}`);
    if (!isCurrentRequest()) return;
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
    renderPayouts();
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
    state.payouts[index] = payout;
  } else {
    state.payouts.unshift(payout);
  }
}

async function readPayoutSnapshot(id, isCurrent = () => true) {
  const detail = await api(`/admin/payouts/${id}`);
  if (!isCurrent()) return null;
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
  state.selectedPayoutDetail = detail;
  state.recipientsLoadError = null;
  state.recipients = recipients;
  if (payout.status !== "draft") prunePayoutSelection(id, payoutMemberIds(recipients));
  for (const recipient of recipients) {
    delete state.recipientRefreshRequired[Number(recipient.id)];
  }
  upsertPayoutInList(payout);
}

async function refreshSelectedPayout({ silent = false, clearMissing = true } = {}) {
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
    const snapshot = await readPayoutSnapshot(payoutId, isCurrentRequest);
    if (!snapshot || !isCurrentRequest()) return false;
    applySelectedPayoutSnapshot(snapshot.detail, snapshot.recipients);
    return true;
  } catch (error) {
    if (!isCurrentRequest()) return false;
    if (clearMissing && error?.status === 404) {
      removePayoutFromHistory(payoutId);
      return false;
    }
    logLoadError("refreshSelectedPayout", error);
    state.recipientsLoadError = error?.message || "Ошибка загрузки";
    if (!silent)
      setErrorAndRender(error.message || "Не удалось обновить выплату");
    return false;
  } finally {
    if (isCurrentRequest()) setLoadingAndRender("recipients", false);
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

function clearPayoutAccess(message) {
  const active = document.activeElement;
  const sendActionWasFocused = state.activeMobileView === "users" && active?.matches('[data-action="send-payout"]');
  state.initData = "";
  state.lastCopiedRecipientSnapshot = null;
  clearConfirmation();
  state.adminRole = null;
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
  state.loading.users = false;
  state.loading.payouts = false;
  stopAdminEvents();
  disableInboxAccess();
  setError(message);
  clearPayoutSelection();
  // The selected payout no longer exists in the UI. Keep focus in its screen navigation.
  if (sendActionWasFocused && active.closest(".hidden, [hidden]") &&
      [active, document.body].includes(document.activeElement)) {
    document.querySelector('[data-mobile-view="users"]').focus();
  }
}

export async function deleteSelectedPayout(payoutId, expectedStatus) {
  const id = Number(payoutId);
  if (!canUseApi() || !Number.isInteger(id) || id < 1) return false;
  const initData = state.initData;
  await api(`/admin/payouts/${id}?${new URLSearchParams({ expected_status: expectedStatus })}`, {
    method: "DELETE",
  });
  if (state.initData !== initData) return false;
  removePayoutFromHistory(id);
  setToast(`Выплата #${id} скрыта из истории.`, "success");
  renderApp();
  void schedulePayoutsRefresh({ silent: true });
  return true;
}

function removePayoutFromHistory(id) {
  state.pendingPayoutSends.delete(id);
  state.deferredPayoutNotices.delete(id);
  state.payouts = state.payouts.filter((item) => Number(item.id) !== id);
  if (Number(state.selectedPayoutId) === id) clearPayoutSelection();
}

export function clearPayoutSelection() {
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

export function isSelectedPayoutRefreshing() {
  const entry = selectedRefreshPromises.get(Number(state.selectedPayoutId));
  return entry?.requestId === state.selectedPayoutRequestId;
}

export function scheduleSelectedPayoutRefresh({ silent = true } = {}) {
  if (!state.initData || !state.selectedPayoutId) return Promise.resolve();
  const payoutId = Number(state.selectedPayoutId);
  const existing = selectedRefreshPromises.get(payoutId);
  if (
    existing &&
    existing.requestId === state.selectedPayoutRequestId
  ) {
    existing.repeatRequested = true;
    return existing.promise;
  }

  const entry = {
    requestId: null,
    repeatRequested: false,
    promise: null,
  };
  const request = refreshSelectedPayout({ silent });
  entry.requestId = state.selectedPayoutRequestId;
  entry.promise = request
    .then(() => {
      if (
        entry.repeatRequested &&
        entry.requestId === state.selectedPayoutRequestId &&
        Number(state.selectedPayoutId) === payoutId
      ) {
        if (selectedRefreshPromises.get(payoutId) === entry)
          selectedRefreshPromises.delete(payoutId);
        return scheduleSelectedPayoutRefresh({ silent });
      }
      return undefined;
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

export function handleAdminEvent(type, payload = {}) {
  if (type === "ping" || !state.initData) return;
  if (type === "chat.changed") {
    void refreshInboxFromEvent(payload.conversation_id);
    return;
  }
  if (type === "users_changed") {
    void loadUsers({ reset: true, silent: true });
    void loadStudyGroups();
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

function handleAdminEventsError(source, openedAt) {
  if (source !== adminEventsSource) return;
  if (openedAt && Date.now() - openedAt > 15000) adminEventsReconnectAttempts = 0;
  stopAdminEvents({ resetRecovery: false });
  if (!adminEventsWarningShown) {
    adminEventsWarningShown = true;
    setToast("Realtime обновление временно недоступно.", "warning");
    renderApp();
  }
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
        openedAt = Date.now();
        adminEventsWarningShown = false;
        void refreshInboxFromEvent(null, { reconnect: true });
        if (retryTokenRefresh) {
          // A slot switch or listener disconnect can drop notifications.
          void scheduleSelectedPayoutRefresh({ silent: true });
          void schedulePayoutsRefresh({ silent: true, resetHistory: true });
          void loadUsers({ reset: true, silent: true });
          void loadStudyGroups();
        }
      });
      source.addEventListener("ping", () => handleAdminEvent("ping", {}));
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
        clearPayoutAccess(error.message);
        return null;
      }
      stopAdminEvents({ resetRecovery: false });
      if (retryTokenRefresh && !adminEventsWarningShown) {
        adminEventsWarningShown = true;
        setToast("Realtime обновление временно недоступно.", "warning");
        renderApp();
      }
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
    state.selectedPayoutDetail = null;
    state.recipients = [];
    state.expandedRecipients.clear();
  }
  state.selectedPayoutId = nextId;
  const refresh = refreshSelectedPayout({
    silent: requireSuccessfulLoad,
    clearMissing: !requireSuccessfulLoad,
  });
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
    const refreshed = await refreshSelectedPayout({ silent: true });
    if (!isCurrentSelection()) return;
    const latest = state.recipients.find((item) => Number(item.id) === id);
    if (!postError) {
      setToast(refreshed ? "Повтор поставлен в очередь." : "Повтор поставлен в очередь. Обновите список получателей.",
        refreshed ? "success" : "warning");
    } else if (refreshed && latest?.delivery_retry_count > retryCount) {
      setToast("Статус доставки и число повторов обновлены.", "warning");
    } else {
      const message = postError.status === 404
        ? "Повтор доставки недоступен. Проверьте выплату."
        : postError.status && postError.status < 500
          ? postError.message
          : "Ответ на запрос повтора не получен.";
      setToast(refreshed ? message : `${message} Обновите список получателей.`, "warning");
    }
  } finally {
    setLoadingAndRender("retryRecipient", false);
  }
}

async function markPaid(recipientId, expectedSnapshotVersion, expectedPayoutId) {
  if (!canUseApi() || !state.selectedPayoutId || markPaidInFlight) return;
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
  if (state.recipientRefreshRequired[id]) return;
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
    const message = error?.message || "Ошибка сервера";
    if (error?.status === 409) {
      const payoutClosed = ["payout_closed", "payout_cancelled"].includes(error?.conflictType);
      if (isSelectedPayout() && payoutClosed) {
        state.recipientRefreshRequired[id] = true;
        state.recipientOperationError[id] = message;
        renderApp();
        const refreshed = await refreshSelectedPayout();
        if (!refreshed && isSelectedPayout()) {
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
        const refreshed = await refreshSelectedPayout();
        if (!refreshed && isSelectedPayout()) {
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
