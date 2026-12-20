import { AUTO_HIDE_TOAST_MS, COMPOSER_IDS, USERS_LIMIT } from "./constants.js";
import { composerPeriodLabel } from "./message-limit.js";
import { formatPayoutPeriodLabel, plural } from "./utils.js";

export { formatPayoutPeriodLabel } from "./utils.js";

export const PAYMENT_MARK_UNCONFIRMED =
  "Сервер не подтвердил отметку оплаты. Сверьте статус получателя и уже выполненный перевод. Не переводите повторно.";

export const state = {
  isTelegramEnvironment: Boolean(window.Telegram?.WebApp),
  initData: "",
  authStatus: window.Telegram?.WebApp
    ? "telegram_missing_init_data"
    : "browser",
  activeMobileView: "composer",
  adminRole: null,
  users: [],
  payouts: [],
  paymentStreamInterrupted: false,
  payoutsHasMore: false,
  payoutsPageSize: 100,
  recipients: [],
  usersLoadError: null,
  payoutsLoadError: null,
  recipientsLoadError: null,
  selectedUsers: new Set(),
  selectedUsersByPayout: new Map(),
  selectionGenerationByPayout: new Map(),
  payoutSelectionRevision: 0,
  pendingPayoutPreview: null,
  pendingPayoutSends: new Map(),
  selectedPayoutId: null,
  selectedPayoutDetail: null,
  composer: {
    periodStart: "",
    periodEnd: "",
    messageBefore: "",
    messageAfter: "",
  },
  payoutCreateIntent: null,
  payoutCreateCompleted: false,
  usersLimit: USERS_LIMIT,
  usersOffset: 0,
  usersHasMore: false,
  usersSearch: "",
  usersStudyGroupId: "",
  studyGroups: [],
  studyGroupsLoadError: null,
  studyGroupsRequestId: 0,
  recipientFilter: "all",
  expandedRecipients: new Set(),
  recipientOperationError: {},
  unconfirmedPaymentMarks: new Set(),
  recipientRefreshRequired: {},
  recipientSnapshotChecks: new Map(),
  lastCopiedRecipientSnapshot: null,
  loading: {
    users: false,
    payouts: false,
    recipients: false,
    createPayout: false,
    sendPayout: false,
    markPaid: false,
    retryRecipient: false,
    copyRecipientPhone: false,
  },
  loadingRecipientId: null,
  error: null,
  notification: null,
  deferredPayoutNotices: new Map(),
  usersRequestId: 0,
  payoutRequestId: 0,
  payoutsRequestId: 0,
  selectedPayoutRequestId: 0,
  toastTimer: null,
  searchTimer: null,
  previewOpen: false,
  dialogBusy: false,
};

export const $ = (id) => document.getElementById(id);

export function payoutPeriodLabel(payout) {
  if (!payout) return "";
  if (
    payout.period_start_day &&
    payout.period_start_month &&
    payout.period_end_day &&
    payout.period_end_month
  ) {
    return formatPayoutPeriodLabel(
      payout.period_start_day,
      payout.period_start_month,
      payout.period_end_day,
      payout.period_end_month,
    );
  }
  return payout.period_label || "";
}

export function refreshTelegramAuthState() {
  const webApp = window.Telegram?.WebApp;
  state.isTelegramEnvironment = Boolean(webApp);
  const initData = webApp?.initData || "";
  if (state.initData !== initData) {
    state.lastCopiedRecipientSnapshot = null;
    state.recipientSnapshotChecks.clear();
    state.pendingPayoutSends.clear();
    state.unconfirmedPaymentMarks.clear();
  }
  state.initData = initData;
  state.authStatus = !webApp
    ? "browser"
    : state.initData
      ? "ready"
      : "telegram_missing_init_data";
}

export const canUseApi = () => Boolean(state.initData);
export function payoutSendMode() {
  const payout = state.selectedPayoutDetail?.payout;
  if (!canUseApi() || !payout || Number(payout.id) !== Number(state.selectedPayoutId) ||
      state.loading.recipients || state.recipientsLoadError) return null;
  if (payout.status === "draft") return "initial";
  if (["sent", "partially_failed"].includes(payout.status)) return "additional";
  return null;
}

export function payoutSendRecipientCount(mode) {
  if (mode !== "initial") return state.selectedUsers.size;
  const ids = new Set(state.selectedUsers);
  for (const recipient of state.recipients) {
    const id = Number(recipient.user_id);
    if (recipient.status === "pending") ids.add(id);
    else ids.delete(id);
  }
  return ids.size;
}

export function pendingPayoutSend() {
  return state.pendingPayoutSends.get(Number(state.selectedPayoutId));
}

export function canSendPayout() {
  const mode = payoutSendMode();
  return Boolean(mode && !state.loading.sendPayout && payoutSendRecipientCount(mode));
}

export function isPayoutPreviewLoading() {
  const request = state.pendingPayoutPreview;
  return Boolean(request && request.revision === state.payoutSelectionRevision &&
    request.initData === state.initData && request.view === state.activeMobileView);
}

export const payoutMemberIds = (recipients = state.recipients) =>
  new Set(recipients.map((recipient) => Number(recipient.user_id)));

export const additionalSendConfirmLabel = (count) =>
  `Дорассылать ${count} получател${plural(count, "ю", "ям", "ям")}`;

export function savePayoutSelection() {
  ++state.payoutSelectionRevision;
  state.selectedUsersByPayout.set(Number(state.selectedPayoutId), new Set(state.selectedUsers));
}

export function setLoading(key, value) {
  state.loading[key] = value;
}

export function setError(message) {
  state.error = String(message || "").trim() || null;
  setToast(state.error, "error");
}

export function clearError() {
  state.error = null;
  clearNotification();
}

function clearNotificationTimer() {
  if (state.toastTimer) {
    clearTimeout(state.toastTimer);
    state.toastTimer = null;
  }
}

export function clearNotification() {
  clearNotificationTimer();
  state.notification = null;
  const toast = $("toast");
  if (toast) {
    toast.textContent = "";
    toast.className = "toast hidden";
  }
}

export function setToast(message, kind = "info", { dismissOnView, payoutId } = {}) {
  clearNotificationTimer();
  const text = String(message || "").trim();
  state.notification = text ? { kind, message: text, dismissOnView, payoutId } : null;
  if (text) {
    state.toastTimer = window.setTimeout(
      clearNotification,
      kind === "warning" || kind === "error" ? 5000 : AUTO_HIDE_TOAST_MS,
    );
  }
}

export function setMobileView(view) {
  state.activeMobileView = view;
}

export function syncFilterInputs() {
  const input = $("users-search");
  if (input && input.value !== state.usersSearch)
    input.value = state.usersSearch;
}

export function syncComposerFields() {
  for (const [key, id] of Object.entries(COMPOSER_IDS)) {
    if (["messageCount", "validation", "preview"].includes(key)) continue;
    const field = $(id);
    if (field && field.value !== state.composer[key])
      field.value = state.composer[key];
  }
  const period = $("protected-period");
  if (period) period.textContent = composerPeriodLabel(state.composer);
}
