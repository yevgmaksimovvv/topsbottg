import { PAYOUT_WORKFLOW_LABELS } from "./constants.js";
import { showConfirmation } from "./confirmation-dialog.js";
import { PAYOUT_LIFECYCLE_ACTIONS } from "./render-common.js";
import {
  state,
  canUseApi,
  canSendPayout,
  payoutSendMode,
  payoutMemberIds,
  pendingPayoutSend,
  clearError,
  setError,
  setLoading,
  setToast,
  payoutPeriodLabel,
  $,
} from "./store.js";
import {
  api, applySelectedPayoutSnapshot, loadPayouts, prunePayoutSelection,
  reconcileAdditionalPayout, refreshSelectedPayout, scheduleAdminStateRefresh, upsertPayoutInList,
} from "./api.js";
import { renderApp } from "./render-app.js";
import { parsePeriodInput, plural } from "./utils.js";
let sendInFlight = false;
export function payoutDatesValid() {
  return Boolean(
    parsePeriodInput(state.composer.periodStart) &&
      parsePeriodInput(state.composer.periodEnd),
  );
}
export function renderPeriodError(input, { required = false } = {}) {
  const valid = parsePeriodInput(input.value);
  let text = "";
  if (!valid) {
    if (input.value.length === 5) text = "Такой даты нет.";
    else if (required) {
      if (input.value) text = "Введите дату в формате ДД.ММ.";
      else text = input.id === "period-start" ? "Укажите дату начала." : "Укажите дату окончания.";
    }
  }
  $(`${input.id}-error`).textContent = text;
  if (text) input.setAttribute("aria-invalid", "true");
  else input.removeAttribute("aria-invalid");
  return valid;
}

function validate() {
  const a = renderPeriodError($("period-start"), { required: true });
  const b = renderPeriodError($("period-end"), { required: true });
  if (!a || !b) {
    $("payout-validation").textContent = "Проверьте даты периода.";
    $("payout-validation").classList.remove("hidden");
    return null;
  }
  $("payout-validation").classList.add("hidden");
  return {
    period_start_day: a.day,
    period_start_month: a.month,
    period_end_day: b.day,
    period_end_month: b.month,
    message_before_period: state.composer.messageBefore,
    message_after_period: state.composer.messageAfter,
  };
}
function newPayoutRequestKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
}

export async function createPayout() {
  if (state.loading.createPayout || state.payoutCreateCompleted || !canUseApi()) return;
  if (!state.payoutCreateIntent) {
    const payload = validate();
    if (!payload) return;
    state.payoutCreateIntent = {
      key: newPayoutRequestKey(),
      body: JSON.stringify({ ...payload, require_idempotency: true }),
      rejected: false,
    };
  }
  const intent = state.payoutCreateIntent;
  const initData = state.initData;
  const startingPayoutId = Number(state.selectedPayoutId || 0);
  const startingRequestId = state.selectedPayoutRequestId;
  const startingView = state.activeMobileView;
  const focusOrigin = document.activeElement;
  const isStartingContextCurrent = () =>
    Number(state.selectedPayoutId || 0) === startingPayoutId &&
    state.selectedPayoutRequestId === startingRequestId &&
    state.activeMobileView === startingView;
  $("create-success").classList.add("hidden");
  clearError();
  setLoading("createPayout", true);
  renderApp();
  try {
    const payout = await api("/admin/payouts", {
      method: "POST",
      headers: { "Idempotency-Key": intent.key },
      body: intent.body,
    });
    if (state.initData !== initData) return;
    if (!Number.isInteger(payout?.id) || payout.id < 1) {
      throw new Error("Сервер вернул неполные данные о выплате.");
    }
    state.payoutCreateIntent = null;
    state.payoutCreateCompleted = true;
    const selectNewPayout = isStartingContextCurrent() && startingPayoutId !== payout.id;
    if (!state.selectedUsersByPayout.has(payout.id)) {
      state.selectedUsersByPayout.set(payout.id, new Set());
    }
    if (selectNewPayout) {
      clearError();
      ++state.selectedPayoutRequestId;
      ++state.payoutSelectionRevision;
      state.selectedUsers.clear();
      state.selectedPayoutId = payout.id;
      state.selectedPayoutDetail = { payout };
      state.recipients = [];
      state.recipientsLoadError = null;
    }
    upsertPayoutInList(payout);
    if (state.activeMobileView !== "composer") {
      setToast(`Выплата #${payout.id} создана.`, "success", { dismissOnView: "composer" });
    }
    const c = $("create-success");
    const text = document.createElement("div");
    text.setAttribute("role", "status");
    text.textContent = `Выплата #${payout.id} создана · ${payoutPeriodLabel(payout)}`;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button button-primary";
    button.dataset.action = "go-selection";
    button.dataset.payoutId = String(payout.id);
    button.textContent = "Выбрать получателей";
    c.replaceChildren(text, button);
    c.classList.remove("hidden");
    void scheduleAdminStateRefresh({
      selected: selectNewPayout,
      payouts: true,
      silent: true,
    });
  } catch (e) {
    if (state.initData !== initData) return;
    if (e.status === 422) {
      intent.rejected = true;
    } else if ([400, 409, 410].includes(e.status)) {
      state.payoutCreateIntent = null;
      if (isStartingContextCurrent()) setError(`Не удалось создать выплату: ${e.message}`);
    }
  } finally {
    const canRestoreFocus =
      state.initData === initData && state.activeMobileView === startingView &&
      document.activeElement === focusOrigin && focusOrigin?.closest('[data-action-form="create-payout"]');
    setLoading("createPayout", false);
    renderApp();
    if (canRestoreFocus) {
      const destination = state.payoutCreateCompleted
        ? $("create-success")
        : document.querySelector('[data-action="create-payout"]');
      destination.focus();
    }
  }
}
export async function sendPayout(selectedIds, confirmedIds) {
  const pending = pendingPayoutSend();
  if (sendInFlight || !canUseApi() || (!pending && !canSendPayout())) return;
  const additional = !pending && payoutSendMode() === "additional";
  const id = Number(state.selectedPayoutId);
  const payoutRequestId = state.selectedPayoutRequestId;
  const selectionRevision = state.payoutSelectionRevision;
  const listRequestId = state.payoutsRequestId;
  const selectionGeneration = state.selectionGenerationByPayout.get(id) || 0;
  const initData = state.initData;
  const retryButton = pending && document.querySelector('[data-action="send-payout"]');
  const retryFocusOrigin = pending && document.activeElement;
  const ids = pending?.ids ?? [...selectedIds];
  const isSameSession = () => state.initData === initData;
  const isSelected = () => isSameSession() && Number(state.selectedPayoutId) === id;
  const isCurrent = () => isSelected() && state.selectedPayoutRequestId === payoutRequestId;
  const reportResult = (message, kind) => {
    state.deferredPayoutNotices.set(id, { message, kind });
  };
  if (!pending && ((additional ? !ids.length : !confirmedIds?.length) ||
      ids.some((userId) => !state.selectedUsers.has(userId)))) return;
  const intent = additional ? null : pending ?? {
    key: newPayoutRequestKey(),
    body: JSON.stringify({ user_ids: ids, confirmed_user_ids: confirmedIds }),
    ids,
    count: confirmedIds.length,
    selectionGeneration,
  };
  if (intent) state.pendingPayoutSends.set(id, intent);
  if (pending) pending.checking = true;
  let refreshAfterSend = false;
  sendInFlight = true;
  setLoading("sendPayout", true);
  renderApp();
  try {
    const result = await api(`/admin/payouts/${id}/${additional ? "send-additional" : "send-selected-v2"}`, {
      method: "POST",
      body: intent?.body ?? JSON.stringify({ user_ids: ids }),
      headers: intent ? { "Idempotency-Key": intent.key } : undefined,
    });
    if (!isSameSession()) return;
    if (intent) {
      if (result?.payout_id !== id || result.status !== "queued" || result.recipient_count !== intent.count) {
        throw new Error("Сервер не подтвердил запуск рассылки.");
      }
      state.pendingPayoutSends.delete(id);
      if ((state.selectionGenerationByPayout.get(id) || 0) === intent.selectionGeneration) {
        prunePayoutSelection(id, ids);
      }
      reportResult(`Рассылка для выплаты #${id} запущена.`, "success");
    } else {
      const payout = result?.detail?.payout || result?.payout;
      const recipients = result?.recipients;
      const count = result?.added_count;
      if (Number(payout?.id) !== id || !Array.isArray(recipients) || !Number.isInteger(count)) {
        throw new Error("Сервер вернул неполный снимок выплаты.");
      }
      if ((state.selectionGenerationByPayout.get(id) || 0) === selectionGeneration) {
        prunePayoutSelection(id, payoutMemberIds(recipients));
      }
      if (isCurrent()) {
        applySelectedPayoutSnapshot({ payout }, recipients);
      } else if (!isSelected() && state.payoutsRequestId === listRequestId) {
        upsertPayoutInList(payout);
      }
      reportResult(count
        ? `${plural(count, "Добавлен", "Добавлено", "Добавлено")} ${count} ${plural(count, "получатель", "получателя", "получателей")}. Рассылка запущена`
        : "Все выбранные уже входят в выплату", "success");
    }
    refreshAfterSend = true;
  } catch (error) {
    if (!isSameSession()) return;
    if (intent) {
      if (!error.status || error.status === 408 || error.status >= 500 || (pending && error.status === 404)) {
        intent.retryStatus = error.status === 404 ? "unavailable" : "unconfirmed";
        const hint = intent.retryStatus === "unavailable"
          ? "Проверьте историю выплат или обновите приложение."
          : "Повторите запрос.";
        reportResult(`Сервер не подтвердил запуск рассылки для выплаты #${id}. ${hint}`, "warning");
        return;
      }
      state.pendingPayoutSends.delete(id);
    }
    if (!additional && error.conflictPreview && [
      "payout_recipient_set_changed", "payout_recipients_unregistered",
    ].includes(error.conflictType)) {
      if (pending && (!isSelected() || state.activeMobileView !== "users" ||
          document.activeElement !== retryFocusOrigin)) {
        reportResult("Нужно заново сверить состав рассылки. Подтвердите получателей.", "warning");
      } else if (isSelected() && state.payoutSelectionRevision === selectionRevision) {
        return error.conflictPreview;
      }
      return;
    }
    if (additional && (!error.status || error.status >= 500 || error.status === 409)) {
      let members = null;
      try {
        members = await reconcileAdditionalPayout(id, initData);
      } catch {
        // Keep the remaining selection until a server snapshot is available.
      }
      if (!isSameSession()) return;
      if (members && ids.every((userId) => members.has(userId))) {
        reportResult("Все выбранные уже входят в выплату", "success");
        void loadPayouts({ silent: true });
        return;
      }
    }
    const message = additional && error.conflictType === "payout_sending"
      ? "Дождитесь завершения текущей рассылки."
      : additional && error.conflictType === "payout_closed"
        ? "Выплата закрыта."
        : additional && error.conflictType === "payout_cancelled"
          ? "Выплата отменена."
          : !additional && error.conflictType === "payout_send_key_conflict"
          ? "Этот запрос уже использован для другого состава. Проверьте выплату."
          : !additional && error.status === 404
            ? "Отправка недоступна. Обновите приложение и проверьте историю выплат."
            : error.message;
    reportResult(`Не удалось запустить рассылку для выплаты #${id}: ${message}`, "error");
  } finally {
    // Capture focus before either render can hide the action after a final result.
    const retryWasFocused = retryButton === document.activeElement;
    if (pending) pending.checking = false;
    sendInFlight = false;
    setLoading("sendPayout", false);
    if (refreshAfterSend) {
      if (isSelected()) void refreshSelectedPayout({ silent: true });
      void loadPayouts({ silent: true });
    }
    renderApp();
    if (retryWasFocused && isSelected() && state.activeMobileView === "users" &&
        retryButton.closest(".hidden, [hidden]") &&
        [retryButton, document.body].includes(document.activeElement)) {
      const context = $("selection-payout-context");
      if (!context.closest(".hidden, [hidden]")) context.focus();
    }
  }
}

function payoutLifecycleSnapshot(payout) {
  return {
    status: payout.status,
    period_label: payoutPeriodLabel(payout),
    unfinished_recipient_count: state.recipients.filter(({ status }) => status !== "paid" && status !== "cancelled").length,
  };
}

export function confirmPayoutLifecycle(button) {
  const operation = button.dataset.operation;
  const transition = PAYOUT_LIFECYCLE_ACTIONS[operation];
  const menu = button.closest("[data-payout-history-menu]");
  const payout = state.selectedPayoutDetail?.payout;
  const id = Number(payout?.id);
  if (!menu?.open || Number(menu.dataset.payoutHistoryMenu) !== id ||
      !transition?.allowed?.includes(payout?.status) || $("confirm-dialog").open || state.dialogBusy || !canUseApi()) return;
  if (state.loading.recipients || state.recipientsLoadError) {
    setToast(state.loading.recipients
      ? "Дождитесь обновления статуса выплаты."
      : "Не удалось сверить выплату. Выберите её в истории заново.", "warning");
    renderApp();
    return;
  }
  const initData = state.initData;
  const selectionRevision = state.payoutSelectionRevision;
  const confirmation = payoutLifecycleSnapshot(payout);
  const body = JSON.stringify(confirmation);
  const summary = menu.querySelector("summary");
  menu.open = false;
  showConfirmation({
    title: `${transition.label}?`,
    content: `Выплата #${id} · ${confirmation.period_label}\nНезавершённых получателей: ${confirmation.unfinished_recipient_count}.\n${transition.effect}`,
    warning: transition.warning,
    confirmLabel: transition.label,
    cancelLabel: "Назад",
    pendingMessage: transition.progress,
    focusOrigin: summary,
    focusFallback: `[data-payout-history-menu="${id}"] summary`,
    onConfirm: async () => {
      if (state.initData !== initData) return;
      const current = state.selectedPayoutDetail?.payout;
      if (state.payoutSelectionRevision !== selectionRevision || state.activeMobileView !== "payouts" ||
          Number(current?.id) !== id || state.loading.recipients || state.recipientsLoadError ||
          JSON.stringify(payoutLifecycleSnapshot(current)) !== body) {
        setToast("Выплата изменилась. Проверьте её в истории и подтвердите действие заново.", "warning");
        renderApp();
        return;
      }
      const requestId = state.selectedPayoutRequestId;
      const listRequestId = state.payoutsRequestId;
      try {
        const updated = await api(`/admin/payouts/${id}/lifecycle/${operation}`, {
          method: "POST",
          body,
        });
        if (state.initData !== initData) return;
        if (Number(updated?.id) !== id || updated?.status !== transition.result) {
          throw new Error("Сервер не подтвердил результат.");
        }
        if (Number(state.selectedPayoutId) === id && state.selectedPayoutRequestId === requestId) {
          applySelectedPayoutSnapshot({ ...state.selectedPayoutDetail, payout: updated }, state.recipients);
        } else if (state.payoutsRequestId === listRequestId) {
          upsertPayoutInList(updated);
        }
        setToast(`Выплата #${id} ${transition.success}.`, "success");
      } catch (error) {
        if (state.initData !== initData) return;
        const message = error.status === 404
          ? "Действие недоступно. Обновите приложение и проверьте историю выплат."
          : error.status === 409
            ? "Выплата изменилась. Проверьте её в истории и подтвердите действие заново."
            : "Действие не подтверждено. Проверьте историю выплат.";
        setToast(message, "error");
      }
      if (Number(state.selectedPayoutId) === id) void refreshSelectedPayout({ silent: true });
      void loadPayouts({ silent: true });
      renderApp();
    },
  });
}
