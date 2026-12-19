import { PAYOUT_WORKFLOW_LABELS } from "./constants.js";
import {
  state,
  canUseApi,
  canSendPayout,
  payoutSendMode,
  payoutMemberIds,
  clearError,
  setError,
  setLoading,
  setToast,
  payoutPeriodLabel,
  $,
} from "./store.js";
import {
  api, applySelectedPayoutSnapshot, isUnconfirmedWrite, loadPayouts, prunePayoutSelection,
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
function validate() {
  const a = parsePeriodInput(state.composer.periodStart),
    b = parsePeriodInput(state.composer.periodEnd);
  $("period-start-error").textContent = a
    ? ""
    : "Введите реальную дату в формате ДД.ММ.";
  $("period-end-error").textContent = b
    ? ""
    : "Введите реальную дату в формате ДД.ММ.";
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
export async function createPayout() {
  if (state.loading.createPayout || state.payoutCreateCompleted || !canUseApi()) return;
  if (!state.payoutCreateIntent) {
    const payload = validate();
    if (!payload) return;
    const key = Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
      byte.toString(16).padStart(2, "0"),
    ).join("");
    state.payoutCreateIntent = {
      key,
      body: JSON.stringify({ ...payload, require_idempotency: true }),
      rejected: false,
    };
  }
  const intent = state.payoutCreateIntent;
  if (intent.uncertain && !intent.historyChecked) return;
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
      ++state.selectedPayoutRequestId;
      ++state.payoutSelectionRevision;
      state.selectedUsers.clear();
      state.selectedPayoutId = payout.id;
      state.selectedPayoutDetail = { payout };
      state.recipients = [];
      state.recipientsLoadError = null;
    }
    upsertPayoutInList(payout);
    setToast(`Выплата #${payout.id} создана.`, "success");
    const c = $("create-success");
    c.innerHTML = "";
    const text = document.createTextNode(
      `Выплата #${payout.id} создана · ${payoutPeriodLabel(payout)}. `,
    );
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button button-quiet";
    button.dataset.action = "go-selection";
    button.dataset.payoutId = String(Number(payout.id));
    button.textContent = "Перейти к выбору пользователей";
    const next = document.createElement("button");
    next.type = "button";
    next.className = "button button-quiet";
    next.dataset.action = "new-payout-intent";
    next.textContent = "Начать новую выплату";
    c.append(text, button, next);
    c.classList.remove("hidden");
    void scheduleAdminStateRefresh({
      selected: selectNewPayout,
      payouts: true,
      silent: true,
    });
  } catch (e) {
    if (state.initData !== initData) return;
    if (e.payoutCompatibilityRejected) {
      intent.rejected = true;
    } else if (isUnconfirmedWrite(e) || intent.uncertain) {
      intent.uncertain = true;
      intent.historyChecked = false;
      await loadPayouts({ silent: true });
    } else {
      state.payoutCreateIntent = null;
      if (isStartingContextCurrent()) setError(`Не удалось создать выплату. ${e.message}`);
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
        : intent.uncertain && !intent.historyChecked
          ? $("create-check-history")
          : document.querySelector('[data-action="create-payout"]');
      destination.focus();
    }
  }
}
export async function sendPayout(selectedIds, confirmedIds) {
  if (sendInFlight || !canSendPayout()) return;
  const additional = payoutSendMode() === "additional";
  const id = Number(state.selectedPayoutId);
  const payoutRequestId = state.selectedPayoutRequestId;
  const listRequestId = state.payoutsRequestId;
  const selectionGeneration = state.selectionGenerationByPayout.get(id) || 0;
  const initData = state.initData;
  const ids = [...selectedIds];
  const isSameSession = () => state.initData === initData;
  const isSelected = () => isSameSession() && Number(state.selectedPayoutId) === id;
  const isCurrent = () => isSelected() && state.selectedPayoutRequestId === payoutRequestId;
  if ((additional ? !ids.length : !confirmedIds?.length) ||
      ids.some((userId) => !state.selectedUsers.has(userId))) return;
  sendInFlight = true;
  setLoading("sendPayout", true);
  renderApp();
  try {
    const snapshot = await api(`/admin/payouts/${id}/${additional ? "send-additional" : "send-selected"}`, {
      method: "POST",
      body: JSON.stringify(additional
        ? { user_ids: ids }
        : { user_ids: ids, confirmed_user_ids: confirmedIds }),
    });
    if (!isSameSession()) return;
    const payout = snapshot?.detail?.payout || snapshot?.payout;
    const recipients = snapshot?.recipients;
    if (Number(payout?.id) !== id || !Array.isArray(recipients) ||
        (additional && !Number.isInteger(snapshot.added_count))) {
      throw new Error("Результат действия неизвестен. Откройте выплату в истории и проверьте её состояние.");
    }
    if ((state.selectionGenerationByPayout.get(id) || 0) === selectionGeneration) {
      prunePayoutSelection(id, additional ? payoutMemberIds(recipients) : ids);
    }
    if (isCurrent()) {
      applySelectedPayoutSnapshot({ payout }, recipients);
    } else if (!isSelected() && state.payoutsRequestId === listRequestId) {
      upsertPayoutInList(payout);
    }
    const count = snapshot.added_count;
    setToast(additional
      ? count
        ? `${plural(count, "Добавлен", "Добавлено", "Добавлено")} ${count} ${plural(count, "получатель", "получателя", "получателей")}. Рассылка запущена`
        : "Все выбранные уже входят в выплату"
      : `Рассылка для выплаты #${id} запущена.`, "success");
    if (isSelected()) void refreshSelectedPayout({ silent: true });
    void loadPayouts({ silent: true });
  } catch (error) {
    if (!isSameSession()) return;
    if (!additional && error.conflictPreview && [
      "payout_recipient_set_changed", "payout_recipients_unregistered",
    ].includes(error.conflictType)) {
      if (isSelected()) return error.conflictPreview;
      return;
    }
    const uncertain = isUnconfirmedWrite(error);
    if (!additional && (uncertain || error.status === 409)) {
      if (isSelected()) await refreshSelectedPayout({ silent: true });
      if (!isSameSession()) return;
      void loadPayouts({ silent: true });
    }
    if (additional && (uncertain || error.status === 409)) {
      let members = null;
      try {
        members = await reconcileAdditionalPayout(id, initData);
      } catch {
        // Keep the remaining selection until a server snapshot is available.
      }
      if (!isSameSession()) return;
      if (members && ids.every((userId) => members.has(userId))) {
        setToast("Все выбранные уже входят в выплату", "success");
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
          : error.message;
    setError(uncertain
      ? `Рассылка для выплаты #${id}. ${message}`
      : `Не удалось запустить рассылку для выплаты #${id}. ${message}`);
  } finally {
    sendInFlight = false;
    setLoading("sendPayout", false);
    renderApp();
  }
}
