import { extractPaymentSnapshotPhone, paymentSnapshotText } from "./payment-details.js";
import { showConfirmation } from "./confirmation-dialog.js";
import { SEARCH_DEBOUNCE_MS } from "./constants.js";
import { renderApp, renderNavigation } from "./render-app.js";
import { bindNotificationPosition, renderActionState, renderPreview } from "./render-common.js";
import { bindAdminControls, initAdminControls } from "./admins.js";
import {
  bindTelegramViewportEvents,
  setThemeVariables,
  syncViewportVariables,
  telegramWebApp,
} from "./telegram.js";
import {
  canUseApi,
  clearNotification,
  syncComposerFields,
  additionalSendConfirmLabel,
  canSendPayout,
  isPayoutPreviewLoading,
  payoutMemberIds,
  payoutSendMode,
  pendingPayoutSend,
  savePayoutSelection,
  payoutPeriodLabel,
  refreshTelegramAuthState,
  setToast,
  state,
} from "./store.js";
import {
  api,
  loadPayouts,
  loadStudyGroups,
  loadUsers,
  markPaid,
  retryRecipient,
  clearPayoutSelection,
  refreshSelectedPayout,
  schedulePayoutsRefresh,
  selectPayout,
  prepareInbox,
  updateViewport,
  scheduleSelectedPayoutRefresh,
  startAdminEvents,
  stopAdminEvents,
  interruptPaymentStream,
} from "./api.js";
import { confirmPayoutLifecycle, createPayout, payoutDatesValid, renderPeriodError, sendPayout } from "./render-payouts.js";
import { bindMessageEditors } from "./message-editor.js";
import { canRetryRecipient, renderRecipients } from "./render-recipients.js";
import { renderUsers } from "./render-users.js";
import { plural } from "./utils.js";

let goSelectionInFlight = false;
const periodComposing = new WeakSet();

function bindPeriodInput(id, stateKey) {
  const input = document.getElementById(id);
  input.addEventListener("compositionstart", () => periodComposing.add(input));
  input.addEventListener("compositionend", () => {
    periodComposing.delete(input);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  input.addEventListener("input", (event) => {
    const caret = input.selectionStart ?? input.value.length;
    const digitCount = input.value.slice(0, caret).replace(/\D/g, "").length;
    const digits = input.value.replace(/\D/g, "").slice(0, 4);
    const formatted =
      digits.length > 2 ? `${digits.slice(0, 2)}.${digits.slice(2)}` : digits;
    input.value = formatted;
    const nextCaret = Math.min(
      formatted.length,
      digitCount > 2 ? digitCount + 1 : digitCount,
    );
    input.setSelectionRange(nextCaret, nextCaret);
    state.composer[stateKey] = formatted;
    const validation = document.getElementById("payout-validation");
    const valid = renderPeriodError(input, { required: !validation.classList.contains("hidden") });
    if (payoutDatesValid()) validation.classList.add("hidden");
    if (!event.isComposing && !periodComposing.has(input) && valid) input.blur();
    syncComposerFields();
    renderPreview();
  });
}

async function copyRecipientPhone(recipientId, payoutId) {
  const id = Number(recipientId);
  if (!canUseApi() || !payoutId || Number(payoutId) !== state.selectedPayoutId ||
      state.loading.copyRecipientPhone)
    return;

  const recipient = state.recipients.find((item) => Number(item.id) === id);
  if (
    !recipient || recipient.status !== "payment_received" ||
    !["sending", "sent", "partially_failed"].includes(state.selectedPayoutDetail?.payout?.status) ||
    Number(recipient.payment_snapshot_version) <= 0 ||
    state.paymentStreamInterrupted || state.loading.recipients || state.recipientsLoadError || state.recipientRefreshRequired[id]
  ) {
    setToast("Актуальные реквизиты недоступны. Обновите выплату.", "warning");
  } else {
    const result = extractPaymentSnapshotPhone(recipient.payment_profile_snapshot);
    if (result.status === "missing") {
      setToast("Телефон не найден", "warning");
    } else if (result.status === "ambiguous") {
      setToast("Найдено несколько номеров. Выберите нужный вручную", "warning");
    } else {
      const snapshotVersion = Number(recipient.payment_snapshot_version || 0);
      const initData = state.initData;
      const selectionRevision = state.payoutSelectionRevision;
      const isCurrentCard = () =>
        state.initData === initData &&
        state.payoutSelectionRevision === selectionRevision &&
        state.activeMobileView === "recipients" &&
        document.querySelector(`[data-recipient-details="${id}"]:not(.hidden)`) &&
        state.recipients.some((item) => Number(item.id) === id &&
          Number(item.payment_snapshot_version || 0) === snapshotVersion);
      state.loading.copyRecipientPhone = true;
      renderRecipients();
      try {
        await navigator.clipboard.writeText(result.phone);
        if (state.initData !== initData) return;
        state.lastCopiedRecipientSnapshot = { recipientId: id, version: snapshotVersion };
        if (isCurrentCard()) state.recipientSnapshotChecks.delete(id);
        if (isCurrentCard()) setToast("Номер телефона скопирован", "success");
      } catch {
        if (isCurrentCard())
          setToast("Не удалось скопировать. Выделите данные вручную.", "warning");
      } finally {
        state.loading.copyRecipientPhone = false;
        renderApp();
      }
      return;
    }
  }
  renderApp();
}

function refreshRecipientDetails(checkId = null) {
  const payout = state.selectedPayoutDetail?.payout;
  if (!["sending", "sent", "partially_failed"].includes(payout?.status)) return;
  void scheduleSelectedPayoutRefresh({ checkId, repeatIfBusy: false });
}

function bindEvents() {
  document.getElementById("recipients-list")?.addEventListener("click", (event) => {
    const copyButton = event.target.closest?.("[data-copy-recipient]");
    if (copyButton) {
      event.stopPropagation();
      void copyRecipientPhone(
        copyButton.dataset.copyRecipient,
        event.currentTarget.dataset.renderPayoutId,
      );
      return;
    }
    const expander = event.target.closest?.("[data-expand-recipient]");
    if (!expander) return;
    const id = Number(expander.dataset.expandRecipient);
    if (state.expandedRecipients.delete(id)) {
      renderRecipients();
      return;
    }
    state.expandedRecipients.add(id);
    if (state.recipients.some((recipient) =>
      Number(recipient.id) === id && recipient.status === "payment_received")) refreshRecipientDetails(id);
    renderRecipients();
  });
  document.addEventListener("input", (event) => {
    if (event.target.id !== "users-search") return;
    state.usersSearch = event.target.value;
    if (state.searchTimer) clearTimeout(state.searchTimer);
    state.searchTimer = window.setTimeout(
      () => loadUsers({ reset: true }),
      SEARCH_DEBOUNCE_MS,
    );
  });
  if (telegramWebApp()?.platform === "ios") {
    const groupFilter = document.getElementById("users-group-filter");
    // The iOS picker can close while leaving the select focused, even without a change.
    groupFilter.addEventListener("pointerdown", (event) => {
      if (event.pointerType === "touch" && document.activeElement === groupFilter) groupFilter.blur();
    }, { passive: true });
  }
  document.addEventListener("change", (event) => {
    if (event.target.id !== "users-group-filter") return;
    state.usersStudyGroupId = event.target.value;
    if (state.searchTimer) clearTimeout(state.searchTimer);
    void loadUsers({ reset: true });
  });
  bindPeriodInput("period-start", "periodStart");
  bindPeriodInput("period-end", "periodEnd");

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      const menu = document.querySelector("[data-payout-history-menu][open]");
      if (!menu) return;
      event.preventDefault();
      menu.open = false;
      menu.querySelector("summary").focus();
    }
    if (event.key === "Enter" && event.repeat && (
      event.target.closest?.("[data-payout-history-menu]") ||
      (event.target.matches?.("input, button") && event.target.closest('[data-action-form="create-payout"]'))
    )) {
      event.preventDefault();
    }
  });

  document.addEventListener("mousedown", (event) => {
    const create = event.target.closest('[data-action="create-payout"]');
    if (create && (event.detail > 1 || create.getAttribute("aria-disabled") === "true")) {
      event.preventDefault();
    }
  });

  document.addEventListener("click", async (event) => {
    const historyMenu = document.querySelector("[data-payout-history-menu][open]");
    if (historyMenu && !historyMenu.contains(event.target)) historyMenu.open = false;
    const navigation = event.target.closest("[data-mobile-view]");
    if (navigation) {
      const returning = state.activeMobileView !== "recipients" && navigation.dataset.mobileView === "recipients";
      state.activeMobileView = navigation.dataset.mobileView;
      if (returning && state.expandedRecipients.size) refreshRecipientDetails();
      renderNavigation();
      return;
    }

    const action = event.target.closest("[data-action]");
    if (action) {
      switch (action.dataset.action) {
        case "toggle-preview": {
          const previewDialog = document.getElementById("preview-dialog");
          if (!previewDialog.open) {
            const backButton = telegramWebApp()?.BackButton;
            const closePreview = () => { if (previewDialog.open) previewDialog.close(); };
            previewDialog.addEventListener("close", () => {
              state.previewOpen = false;
              backButton?.offClick?.(closePreview);
              backButton?.hide?.();
              renderApp();
            }, { once: true });
            state.previewOpen = true;
            renderApp();
            previewDialog.showModal();
            backButton?.onClick?.(closePreview);
            backButton?.show?.();
          }
          return;
        }
        case "close-preview":
          document.getElementById("preview-dialog")?.close();
          return;
        case "clear-payout":
          clearPayoutSelection();
          return;
        case "load-more-payouts":
          await loadPayouts({ loadMore: true });
          return;
        case "payout-lifecycle":
          confirmPayoutLifecycle(action);
          return;
        case "open-history":
          state.activeMobileView = "payouts";
          renderNavigation();
          document.querySelector('[data-mobile-view="payouts"]').focus();
          return;
        case "create-payout":
          event.preventDefault();
          if (event.detail <= 1) await createPayout();
          return;
        case "review-create-history":
          state.activeMobileView = "payouts";
          renderNavigation();
          document.querySelector('[data-mobile-view="payouts"]').focus();
          void schedulePayoutsRefresh({ silent: false });
          return;
        case "new-payout-intent": {
          if (!canUseApi() || state.loading.createPayout) return;
          if (state.payoutCreateCompleted) {
            state.payoutCreateCompleted = false;
            document.getElementById("create-success").classList.add("hidden");
            clearNotification();
            renderApp();
            document.getElementById("period-start").focus();
            return;
          }
          const intent = state.payoutCreateIntent;
          if (!intent || (intent.uncertain && !intent.historyChecked)) return;
          showConfirmation({
            title: "Начать новую выплату?",
            content: "Предыдущая выплата могла сохраниться. Проверьте историю перед созданием новой.",
            confirmLabel: "Начать новую",
            focusOrigin: action,
            focusFallback: "#period-start",
            onConfirm: () => {
              if (state.payoutCreateIntent === intent && !state.loading.createPayout) {
                state.payoutCreateIntent = null;
                renderApp();
              }
            },
          });
          return;
        }
        case "go-selection":
          if (goSelectionInFlight) return;
          {
            const payoutId = Number(action.dataset.payoutId);
            if (!Number.isInteger(payoutId) || payoutId <= 0) {
              setToast("Не удалось определить созданную выплату.", "error");
              renderApp();
              return;
            }
            const originView = state.activeMobileView;
            const initData = state.initData;
            const focusOrigin = document.activeElement;
            goSelectionInFlight = true;
            try {
              const selected = Number(state.selectedPayoutId) === payoutId ||
                await selectPayout(payoutId, { requireSuccessfulLoad: true });
              if (state.initData !== initData || state.activeMobileView !== originView ||
                  document.activeElement !== focusOrigin) return;
              if (!selected) {
                setToast(
                  `Не удалось загрузить выплату #${payoutId}. Вы остались в текущем разделе.`,
                  "error",
                );
                renderApp();
                return;
              }
              state.activeMobileView = "users";
              renderNavigation();
              document.querySelector('[data-mobile-view="users"]').focus();
            } finally {
              goSelectionInFlight = false;
            }
          }
          return;
        case "send-payout": {
          const pending = pendingPayoutSend();
          if (!pending && (!canSendPayout() || isPayoutPreviewLoading())) return;
          const payout = state.selectedPayoutDetail?.payout;
          if (!payout) {
            if (pending) await sendPayout();
            return;
          }
          const mode = pending ? "initial" : payoutSendMode();
          const additional = mode === "additional";
          const revision = state.payoutSelectionRevision;
          const recipientIds = [...state.selectedUsers];
          const initData = state.initData;
          const view = state.activeMobileView;
          const isSameSelection = () => state.payoutSelectionRevision === revision &&
            Number(state.selectedPayoutId) === Number(payout.id) &&
            state.initData === initData && state.activeMobileView === view;
          const present = (preview = null, changed = false) => {
            if (!isSameSelection()) return;
            if (additional ? payoutSendMode() !== mode : state.selectedPayoutDetail?.payout?.status !== "draft") {
              if (changed) {
                setToast("Выплата изменилась. Откройте актуальный список получателей.", "warning");
                renderApp();
              }
              return;
            }
            const count = preview?.recipient_count ?? recipientIds.length;
            const blocked = preview?.recipients.some((recipient) => !recipient.registered);
            const warning = blocked
              ? "Проверьте регистрацию отмеченных получателей перед отправкой."
              : !count
                ? "Добавьте хотя бы одного получателя."
                : changed
                  ? "Состав изменился. Проверьте обновлённый список."
                  : "";
            showConfirmation({
              title: additional ? "Подтвердить дорассылку" : "Подтвердить рассылку",
              content: `Выплата: #${payout.id}\nПериод: ${payoutPeriodLabel(payout)}\n${additional ? "Новых получателей" : "Получателей"}: ${count}`,
              recipients: preview?.recipients,
              focusOrigin: action,
              warning,
              hideClose: true,
              confirmDisabled: Boolean(blocked || !count),
              confirmLabel: additional
                ? additionalSendConfirmLabel(count)
                : `Разослать ${count} ${plural(count, "пользователю", "пользователям", "пользователям")}`,
              onConfirm: async () => {
                if (!isSameSelection() || !canSendPayout() || payoutSendMode() !== mode) {
                  if (canUseApi()) {
                    setToast("Выплата или выбор изменились. Подтвердите отправку заново.", "warning");
                    renderApp();
                  }
                  return;
                }
                const updated = await sendPayout(recipientIds, preview?.recipients.map((recipient) => recipient.user_id));
                if (updated) return () => present(updated, true);
              },
            });
          };
          if (pending) {
            const updated = await sendPayout();
            if (updated) present(updated, true);
            return;
          }
          if (additional) {
            present();
            return;
          }
          state.pendingPayoutPreview?.controller.abort();
          const request = { revision, initData, view, controller: new AbortController() };
          state.pendingPayoutPreview = request;
          renderActionState();
          let preview;
          try {
            const snapshot = await api(`/admin/payouts/${payout.id}/send-preview`, {
              method: "POST",
              body: JSON.stringify({ user_ids: recipientIds }),
              signal: request.controller.signal,
            });
            if (!Array.isArray(snapshot?.recipients) || snapshot.recipient_count !== snapshot.recipients.length) {
              throw new Error("Сервер вернул неполный список получателей.");
            }
            if (state.pendingPayoutPreview === request) preview = snapshot;
          } catch (error) {
            if (state.pendingPayoutPreview === request && isSameSelection()) {
              setToast(`Не удалось сверить получателей: ${error.message}`, "error");
              renderApp();
            }
          } finally {
            if (state.pendingPayoutPreview === request) {
              state.pendingPayoutPreview = null;
              renderActionState();
            }
          }
          if (preview) present(preview);
          return;
        }
        case "clear-selection":
          if (!state.selectedUsers.size) return;
          state.selectedUsers.clear();
          savePayoutSelection();
          renderUsers();
          return;
        case "load-more-users":
          await loadUsers({ reset: false });
          return;
        case "dismiss-toast":
          clearNotification();
          renderApp();
          return;
        case "reconnect-events":
          if (state.paymentStreamInterrupted) void startAdminEvents(true);
          return;
        case "refresh-recipients":
          void scheduleSelectedPayoutRefresh({ repeatIfBusy: false });
          return;
        case "retry-recipient": {
          const id = Number(action.dataset.recipientId);
          const recipient = state.recipients.find((item) => Number(item.id) === id);
          const payout = state.selectedPayoutDetail?.payout;
          if (!canRetryRecipient(recipient, payout?.status)) return;
          const payoutId = Number(payout.id);
          const retryCount = recipient.delivery_retry_count;
          const selectionRevision = state.payoutSelectionRevision;
          showConfirmation({
            title: "Повторить отправку уведомления в Telegram?",
            content: `Выплата #${payoutId} · ${payoutPeriodLabel(payout)}\nПолучатель: ${recipient.full_name || "Пользователь"} · #${recipient.user_id}`,
            confirmLabel: "Повторить отправку уведомления",
            pendingMessage: "Проверяем отправку уведомления…",
            focusFallback: `[data-expand-recipient="${id}"]`,
            onConfirm: () => retryRecipient(payoutId, id, retryCount, selectionRevision),
          });
          return;
        }
        case "mark-paid": {
          const recipient = state.recipients.find(
            (item) => Number(item.id) === Number(action.dataset.recipientId),
          );
          const payout = state.selectedPayoutDetail?.payout;
          if (
            !recipient || !payout || state.loading.markPaid || state.loading.recipients ||
            state.paymentStreamInterrupted || state.recipientsLoadError ||
            state.recipientRefreshRequired[Number(recipient.id)] ||
            recipient.status !== "payment_received" || Number(recipient.payment_snapshot_version) <= 0 ||
            !paymentSnapshotText(recipient.payment_profile_snapshot) ||
            ["draft", "completed", "cancelled"].includes(payout.status)
          ) return;
          const confirmedPayoutId = Number(payout.id);
          const details = paymentSnapshotText(recipient.payment_profile_snapshot);
          showConfirmation({
            title: "Отметить выполненный перевод?",
            content: `${recipient.full_name}\nВыплата #${payout.id} · ${payoutPeriodLabel(payout)}${details ? `\n\n${details}` : ""}`,
            warning: details
              ? "Отметьте только перевод, уже выполненный вне бота по показанным реквизитам."
              : "Отметьте только перевод, уже выполненный вне бота для этого получателя.",
            confirmLabel: "Отметить выплаченным",
            focusFallback: `[data-expand-recipient="${Number(recipient.id)}"]`,
            onConfirm: () => markPaid(
              Number(recipient.id),
              Number(recipient.payment_snapshot_version || 0),
              confirmedPayoutId,
            ),
          });
          return;
        }
        default:
          break;
      }
    }

    if (event.target.closest("[data-dialog-cancel]")) return;
    const payoutButton = event.target.closest(".payout-row[data-payout-id]");
    if (payoutButton) {
      await selectPayout(Number(payoutButton.dataset.payoutId));
      return;
    }
    if (event.target.closest("input[data-user-id]")) return;

    const filter = event.target.closest("[data-filter]");
    if (filter) {
      state.recipientFilter = filter.dataset.filter;
      renderRecipients();
    }
  });

  document.addEventListener("change", (event) => {
    const checkbox = event.target.closest?.("input[data-user-id]");
    if (!checkbox) return;
    const id = Number(checkbox.dataset.userId);
    const mode = payoutSendMode();
    if (!mode || state.loading.sendPayout || payoutMemberIds().has(id)) {
      renderUsers();
      return;
    }
    checkbox.checked
      ? state.selectedUsers.add(id)
      : state.selectedUsers.delete(id);
    savePayoutSelection();
    renderUsers();
  });

  document.addEventListener("submit", (event) => {
    if (!event.target.matches('[data-action-form="create-payout"]')) return;
    event.preventDefault();
    void createPayout();
  });
}

export async function bootstrap() {
  setThemeVariables();
  refreshTelegramAuthState();
  const webApp = telegramWebApp();
  if (webApp) {
    webApp.ready();
    webApp.expand();
  }
  state.activeMobileView = "composer";
  const defaultMessage =
    "Всем привет!\n" +
    "Выплачиваем зарплату за работу в период {period_label}.\n\n" +
    "Для получения выплаты проверьте или заполните платёжные данные.\n\n" +
    "Если перевод на ваши данные:\n" +
    "укажите фамилию и имя, номер телефона для перевода / СБП, банк.\n\n" +
    "Если перевод на чужие данные:\n" +
    "укажите вашу фамилию и имя, имя владельца, номер телефона владельца, банк.\n\n" +
    "После сохранения бот должен ответить: «Ваше сообщение сохранено».";
  const marker = "{period_label}";
  const markerIndex = defaultMessage.indexOf(marker);
  state.composer.messageBefore = defaultMessage.slice(0, markerIndex);
  state.composer.messageAfter = defaultMessage.slice(
    markerIndex + marker.length,
  );
  document.getElementById("message-before").value =
    state.composer.messageBefore;
  document.getElementById("message-after").value = state.composer.messageAfter;
  bindMessageEditors();
  bindEvents();
  bindNotificationPosition();
  bindAdminControls();
  const selectionBar = document.getElementById("selection-bar");
  const usersScreen = document.querySelector('[data-screen="users"]');
  // Keep the last result reachable above the fixed bar at any wrapped height.
  new ResizeObserver(() => {
    usersScreen.style.setProperty("--selection-bar-height", `${selectionBar.offsetHeight}px`);
  }).observe(selectionBar, { box: "border-box" });
  renderApp();
  bindTelegramViewportEvents(() => updateViewport(syncViewportVariables));
  let returnCheck = null;
  const leaveWindow = () => { returnCheck = null; };
  const checkOnReturn = () => {
    if (document.hidden) return leaveWindow();
    if (state.activeMobileView !== "recipients" || !state.expandedRecipients.size) return;
    if (!["sending", "sent", "partially_failed"].includes(state.selectedPayoutDetail?.payout?.status)) return;
    // A single activation can fire visibilitychange, focus and Telegram activated.
    // Only share a read started by this return. A later SSE event still supersedes it.
    if (returnCheck?.revision === state.payoutSelectionRevision) return;
    const token = { revision: state.payoutSelectionRevision };
    returnCheck = token;
    void scheduleSelectedPayoutRefresh().finally(() => {
      if (returnCheck === token) returnCheck = null;
    });
  };
  window.addEventListener("blur", leaveWindow);
  window.addEventListener("focus", checkOnReturn);
  document.addEventListener("visibilitychange", checkOnReturn);
  try {
    telegramWebApp()?.onEvent?.("activated", checkOnReturn);
    telegramWebApp()?.onEvent?.("deactivated", leaveWindow);
  } catch { /* Older clients. */ }
  window.addEventListener("offline", interruptPaymentStream);
  window.addEventListener("online", () => {
    if (!state.paymentStreamInterrupted) return;
    stopAdminEvents();
    void startAdminEvents(true);
  });
  window.addEventListener("pagehide", () => {
    interruptPaymentStream();
    stopAdminEvents();
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) void startAdminEvents(true);
  });
  window.addEventListener("beforeunload", stopAdminEvents);
  if (!canUseApi()) return;
  void startAdminEvents();
  const authTask = initAdminControls();
  void prepareInbox(authTask);
  await Promise.allSettled([
    authTask, loadStudyGroups(), loadUsers({ reset: true }), loadPayouts(),
  ]);
}
