import { extractPaymentSnapshotPhone } from "./payment-details.js";
import { SEARCH_DEBOUNCE_MS } from "./constants.js";
import { renderApp, renderNavigation } from "./render-app.js";
import { historyPayoutAction, renderActionState } from "./render-common.js";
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
  additionalSendConfirmLabel,
  canSendPayout,
  isPayoutPreviewLoading,
  payoutMemberIds,
  payoutSendMode,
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
  clearPayoutSelection,
  deleteSelectedPayout,
  refreshSelectedPayout,
  schedulePayoutsRefresh,
  selectPayout,
  isSelectedPayoutRefreshing,
  startAdminEvents,
  stopAdminEvents,
} from "./api.js";
import { createPayout, sendPayout } from "./render-payouts.js";
import { bindMessageEditors } from "./message-editor.js";
import { bindInbox, configureInboxClient } from "./inbox.js";
import { createInboxApiClient } from "./inbox-client.js";
import { renderRecipients } from "./render-recipients.js";
import { renderUsers } from "./render-users.js";
import { parsePeriodInput, plural } from "./utils.js";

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
    const error = document.getElementById(`${id}-error`);
    const validCompleteDate = formatted.length === 5 && Boolean(parsePeriodInput(formatted));
    error.textContent = formatted.length === 5 && !validCompleteDate ? "\u041f\u0440\u043e\u0432\u0435\u0440\u044c\u0442\u0435 \u0434\u0430\u0442\u0443." : "";
    if (!event.isComposing && !periodComposing.has(input) && validCompleteDate) input.blur();
    document.getElementById("protected-period").textContent =
      `${state.composer.periodStart || "ДД.ММ"} – ${state.composer.periodEnd || "ДД.ММ"}`;
    const preview = document.getElementById("preview");
    if (!preview.classList.contains("hidden")) {
      preview.textContent = `${state.composer.messageBefore}${state.composer.periodStart || "ДД.ММ"} – ${state.composer.periodEnd || "ДД.ММ"}${state.composer.messageAfter}`;
    }
  });
}

async function copyRecipientPhone(recipientId, payoutId) {
  const id = Number(recipientId);
  if (!canUseApi() || !payoutId || Number(payoutId) !== state.selectedPayoutId)
    return;

  const recipient = state.recipients.find((item) => Number(item.id) === id);
  if (
    !recipient ||
    state.loading.recipients ||
    state.recipientsLoadError ||
    state.recipientRefreshRequired[id] ||
    isSelectedPayoutRefreshing()
  ) {
    setToast("Актуальные реквизиты недоступны. Обновите выплату.", "warning");
  } else {
    const result = extractPaymentSnapshotPhone(recipient.payment_profile_snapshot);
    if (result.status === "missing") {
      setToast("Телефон не найден", "warning");
    } else if (result.status === "ambiguous") {
      setToast("Найдено несколько номеров. Выберите нужный вручную", "warning");
    } else {
      try {
        await navigator.clipboard.writeText(result.phone);
        setToast("Номер телефона скопирован", "success");
      } catch {
        setToast("Не удалось скопировать. Выделите данные вручную.", "warning");
      }
    }
  }
  renderApp();
}

function showConfirmation({
  cancelLabel = "Отмена",
  title,
  content,
  warning = "",
  recipients = null,
  confirmDisabled = false,
  hideClose = false,
  pendingMessage = "",
  confirmLabel,
  focusFallback = "",
  focusOrigin = document.activeElement,
  onConfirm,
}) {
  const dialog = document.getElementById("confirm-dialog");
  if (dialog.open) return;
  dialog.querySelector("#dialog-title").textContent = title;
  dialog.querySelector("#dialog-content").textContent = content;
  const recipientList = dialog.querySelector("#dialog-recipients");
  recipientList.replaceChildren();
  recipientList.classList.toggle("hidden", !recipients?.length);
  for (const recipient of recipients || []) {
    const row = document.createElement("li");
    const name = recipient.full_name || "Пользователь";
    const note = [recipient.saved ? "в черновике" : "", recipient.registered ? "" : "без регистрации"]
      .filter(Boolean).join(", ");
    row.textContent = `${name} · #${recipient.user_id}${note ? ` · ${note}` : ""}`;
    recipientList.append(row);
  }
  const warningNode = dialog.querySelector("#dialog-warning");
  warningNode.textContent = warning;
  warningNode.classList.toggle("hidden", !warning);
  const confirmButton = dialog.querySelector("#dialog-confirm");
  confirmButton.textContent = confirmLabel;
  confirmButton.disabled = confirmDisabled;
  const closeButton = dialog.querySelector(".dialog-close");
  if (closeButton) closeButton.classList.toggle("hidden", hideClose);
  const cancelButtons = dialog.querySelectorAll("[data-dialog-cancel]");
  for (const button of cancelButtons) button.onclick = () => dialog.close("cancel");
  const progress = dialog.querySelector("#dialog-progress");
  const setPending = (pending) => {
    dialog.toggleAttribute("data-pending", pending);
    if (pending) dialog.setAttribute("closedby", "none");
    else dialog.removeAttribute("closedby");
    progress.textContent = pending ? pendingMessage : "";
    progress.hidden = !pending;
    if (pending) progress.focus();
    for (const button of cancelButtons) button.disabled = pending;
  };
  setPending(false);
  dialog.oncancel = (event) => {
    if (dialog.hasAttribute("data-pending")) event.preventDefault();
  };
  const handleConfirm = async () => {
    if (state.dialogBusy) return;
    state.dialogBusy = true;
    confirmButton.disabled = true;
    if (pendingMessage) setPending(true);
    try {
      const reopen = await onConfirm();
      if (dialog.open && confirmButton.onclick === handleConfirm) {
        if (typeof reopen === "function") dialog.addEventListener("close", reopen, { once: true });
        dialog.close("confirm");
      }
    } finally {
      state.dialogBusy = false;
      if (confirmButton.onclick === handleConfirm) {
        confirmButton.disabled = confirmDisabled;
        if (pendingMessage) setPending(false);
      }
    }
  };
  confirmButton.onclick = handleConfirm;
  dialog.addEventListener(
    "close",
    () => {
      if (dialog.open || confirmButton.onclick !== handleConfirm) return;
      const active = document.activeElement;
      // The browser restores focus before dispatching close. A later Tab takes precedence.
      if (active && active !== document.body && active !== document.documentElement && !dialog.contains(active)) return;
      if (
        focusOrigin?.isConnected &&
        !focusOrigin.closest(".hidden, [hidden]")
      )
        focusOrigin.focus();
      else if (focusFallback && document.querySelector(focusFallback))
        document.querySelector(focusFallback).focus();
      else
        document
          .querySelector(`[data-mobile-view="${state.activeMobileView}"]`)
          ?.focus();
    },
    { once: true },
  );
  // Native Escape restores the element focused immediately before showModal().
  if (focusOrigin !== document.activeElement) focusOrigin?.focus({ preventScroll: true });
  dialog.showModal();
  const cancelButton = dialog.querySelector(".dialog-actions [data-dialog-cancel]");
  cancelButton.textContent = cancelLabel;
  cancelButton.focus();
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
    state.expandedRecipients.has(id)
      ? state.expandedRecipients.delete(id)
      : state.expandedRecipients.add(id);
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
  document.getElementById("confirm-dialog").addEventListener("keydown", (event) => {
    if (event.key === "Escape" && event.currentTarget.hasAttribute("data-pending")) {
      event.preventDefault();
      event.stopPropagation();
    }
    if (event.key === "Enter" && event.repeat) event.preventDefault();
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
      state.activeMobileView = navigation.dataset.mobileView;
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
        case "delete-payout": {
          const payout = state.selectedPayoutDetail?.payout;
          const historyAction = historyPayoutAction(payout?.status);
          const menu = action.closest("[data-payout-history-menu]");
          const payoutId = Number(payout?.id);
          const dialog = document.getElementById("confirm-dialog");
          if (!historyAction || !menu?.open || Number(menu.dataset.payoutHistoryMenu) !== payoutId ||
              dialog.open || state.dialogBusy) return;
          if (state.loading.recipients || state.recipientsLoadError) {
            setToast(state.loading.recipients
              ? "Дождитесь обновления статуса выплаты."
              : "Не удалось сверить статус. Выберите выплату в истории заново.", "warning");
            renderApp();
            return;
          }
          const expectedStatus = payout.status;
          const initData = state.initData;
          menu.open = false;
          menu.querySelector("summary").focus();
          showConfirmation({
            title: `${historyAction.label}?`,
            content: `Выплата #${payoutId} · ${payoutPeriodLabel(payout)}. ${historyAction.effect}`,
            warning: "Записи о получателях и выплатах сохранятся. Отправленные сообщения нельзя отозвать. Переводы не отменяются.",
            confirmLabel: historyAction.label,
            cancelLabel: historyAction.cancelLabel,
            pendingMessage: "Скрываем выплату…",
            focusFallback: `[data-payout-history-menu="${payoutId}"] summary`,
            onConfirm: async () => {
              if (state.initData !== initData) return;
              try {
                await deleteSelectedPayout(payoutId, expectedStatus);
              } catch (error) {
                if (state.initData !== initData) return;
                const uncertain = !error.status || error.status >= 500;
                if (uncertain || error.status === 409 || error.status === 404) {
                  if (Number(state.selectedPayoutId) === payoutId) {
                    void refreshSelectedPayout({ silent: true });
                  }
                  void schedulePayoutsRefresh();
                }
                const message = uncertain
                  ? "Не удалось подтвердить скрытие. Проверьте историю выплат."
                  : error.status === 404
                    ? "Выплата больше недоступна."
                    : error.message || "Не удалось скрыть выплату.";
                setToast(message, "error");
                renderApp();
              }
            },
          });
          return;
        }
        case "open-history":
          state.activeMobileView = "payouts";
          renderNavigation();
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
          if (!intent) return;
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
          if (!canSendPayout() || isPayoutPreviewLoading()) return;
          const payout = state.selectedPayoutDetail.payout;
          const mode = payoutSendMode();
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
        case "mark-paid": {
          const recipient = state.recipients.find(
            (item) => Number(item.id) === Number(action.dataset.recipientId),
          );
          const payout = state.selectedPayoutDetail?.payout;
          if (
            !recipient || !payout || state.loading.markPaid ||
            recipient.status !== "payment_received" ||
            ["draft", "completed", "cancelled"].includes(payout.status)
          ) return;
          const confirmedPayoutId = Number(payout.id);
          showConfirmation({
            title: "Подтвердить выплату?",
            content: `${recipient.full_name}\nВыплата #${payout.id} · ${payoutPeriodLabel(payout)}`,
            confirmLabel: "Подтвердить оплату",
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
      renderApp();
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
  bindInbox();
  bindEvents();
  bindAdminControls();
  const selectionBar = document.getElementById("selection-bar");
  const usersScreen = document.querySelector('[data-screen="users"]');
  // Keep the last result reachable above the fixed bar at any wrapped height.
  new ResizeObserver(() => {
    usersScreen.style.setProperty("--selection-bar-height", `${selectionBar.offsetHeight}px`);
  }).observe(selectionBar, { box: "border-box" });
  renderApp();
  bindTelegramViewportEvents(syncViewportVariables);
  window.addEventListener("pagehide", stopAdminEvents);
  window.addEventListener("beforeunload", stopAdminEvents);
  if (!canUseApi()) return;
  void startAdminEvents();
  const authTask = initAdminControls().then(() => {
    if (state.adminRole && canUseApi()) configureInboxClient(createInboxApiClient(api));
  });
  await Promise.allSettled([
    authTask, loadStudyGroups(), loadUsers({ reset: true }), loadPayouts(),
  ]);
}
