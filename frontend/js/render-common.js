import {
  state, canUseApi, $, payoutPeriodLabel, payoutSendMode, canSendPayout, isPayoutPreviewLoading, pendingPayoutSend,
} from "./store.js";
import { PAYOUT_WORKFLOW_LABELS } from "./constants.js";
import {
  composerPeriodLabel,
  countComposerMessage,
  MAX_PAYOUT_MESSAGE_LENGTH,
} from "./message-limit.js";
import { escapeHtml } from "./utils.js";
const nameFor = (m, k) => m[k] || "Неизвестный статус";
const payoutProgress = (p) => `\u0412\u044b\u043f\u043b\u0430\u0447\u0435\u043d\u043e: ${Number(p.paid_recipient_count || 0)} \u0438\u0437 ${Number(p.active_recipient_count ?? p.recipient_count ?? 0)}${Number(p.cancelled_recipient_count || 0) ? ` \u00b7 \u041e\u0442\u043c\u0435\u043d\u0435\u043d\u043e: ${Number(p.cancelled_recipient_count)}` : ""}`;
export function renderPayoutsInto(id = "payouts-list") {
  const root = $(id);
  if (!root) return;
  const list = [...state.payouts].sort((a, b) => Number(b.id) - Number(a.id));
  $("payouts-state").textContent = !canUseApi()
    ? "Откройте приложение через Telegram, чтобы загрузить историю."
    : state.loading.payouts
      ? "Загрузка выплат…"
      : state.payoutsLoadError
        ? `Не удалось загрузить историю выплат. ${state.payoutsLoadError}`
        : list.length
          ? ""
          : "Выплат пока нет.";
  const active = document.activeElement;
  const focusedButton = root.contains(active) ? active : null;
  root.innerHTML = list
    .map(
      (p) =>
        `<button type="button" class="payout-row" data-payout-id="${Number(p.id)}"><span class="payout-main"><strong>#${Number(p.id)} · ${escapeHtml(payoutPeriodLabel(p) || "Период не задан")}</strong><span>${escapeHtml(nameFor(PAYOUT_WORKFLOW_LABELS, p.workflow_state))}</span><small>${payoutProgress(p)}</small></span><span class="current-marker">${Number(p.id) === Number(state.selectedPayoutId) ? "Текущая" : "Выбрать"}</span></button>`,
    )
    .join("") + (state.payoutsHasMore
      ? '<button type="button" class="button button-quiet" data-action="load-more-payouts">Загрузить ещё выплаты</button>'
      : "");
  if (focusedButton) {
    const selector = focusedButton.dataset.payoutId
      ? `[data-payout-id="${Number(focusedButton.dataset.payoutId)}"]`
      : '[data-action="load-more-payouts"]';
    const target = root.querySelector(selector) || document.querySelector('[data-mobile-view="payouts"]');
    target?.focus({ preventScroll: true });
  }
}
export function renderPayouts() {
  renderPayoutsInto();
}
export const PAYOUT_LIFECYCLE_ACTIONS = {
  close: {
    label: "Закрыть выплату",
    allowed: ["sent", "partially_failed"],
    result: "completed",
    effect: "Дорассылка и отметка оплаты станут недоступны. Статусы оплаты сохранятся.",
    progress: "Закрываем выплату…",
    success: "закрыта",
  },
  cancel: {
    label: "Отменить выплату",
    allowed: ["draft", "sending", "sent", "partially_failed"],
    result: "cancelled",
    effect: "Работа с выплатой прекратится. Выплата останется в истории.",
    warning: "Отправленные сообщения останутся в Telegram. Отметки об оплате сохранятся.",
    progress: "Отменяем выплату…",
    success: "отменена",
  },
};

export function historyPayoutAction(status) {
  switch (status) {
    case "draft":
      return {
        label: "Скрыть черновик",
        effect: "Черновик будет скрыт из истории. Открыть его снова и продолжить подготовку не получится.",
      };
    case "sent":
    case "partially_failed":
      return {
        label: "Отменить и скрыть",
        cancelLabel: "Назад",
        effect: "Выплата будет отменена и скрыта из истории. Продолжить её или дорассылать сообщения не получится.",
      };
    case "completed":
    case "cancelled":
      return {
        label: "Скрыть из истории",
        effect: "Выплата будет скрыта из истории. Её статус останется прежним.",
      };
    default:
      return null;
  }
}

export function renderCurrentPayout() {
  const p = state.selectedPayoutDetail?.payout;
  const label = p ? `\u0422\u0435\u043a\u0443\u0449\u0430\u044f: #${state.selectedPayoutId} \u00b7 ${payoutPeriodLabel(p)} \u00b7 ${nameFor(PAYOUT_WORKFLOW_LABELS, p.workflow_state)} \u00b7 ${payoutProgress(p)}` : "";
  const history = $("history-current-context");
  if (history) {
    if (!p || !state.selectedPayoutId) {
      const hadFocus = history.contains(document.activeElement);
      history.classList.add("hidden");
      history.replaceChildren();
      delete history.dataset.payoutContext;
      if (hadFocus) document.querySelector('[data-mobile-view="payouts"]')?.focus();
    } else {
      history.classList.remove("hidden");
      const contextKey = `${Number(p.id)}:${p.status}`;
      if (history.dataset.payoutContext !== contextKey) {
        const menuHadFocus = history.querySelector(".history-payout-menu")?.contains(document.activeElement);
        const action = historyPayoutAction(p.status);
        const transitions = Object.entries(PAYOUT_LIFECYCLE_ACTIONS)
          .filter(([, transition]) => transition.allowed.includes(p.status));
        history.dataset.payoutContext = contextKey;
        history.innerHTML = `
          <span></span>
          <div class="history-payout-actions">
            <button type="button" class="button button-quiet" data-action="clear-payout">Снять выбор</button>
            <details class="history-payout-menu" data-payout-history-menu="${Number(p.id)}">
              <summary class="button button-quiet" aria-label="Ещё действия">Ещё</summary>
              <div class="history-payout-menu-content">
                ${transitions.map(([operation, transition]) =>
                  `<button type="button" class="button button-quiet" data-action="payout-lifecycle" data-operation="${operation}">${transition.label}</button>`
                ).join("")}
                ${!transitions.length && !action ? "<span>Действий нет.</span>" : ""}
                ${action
                  ? `<button type="button" class="button button-quiet" data-action="delete-payout">${action.label}</button>`
                  : ""}
              </div>
            </details>
          </div>`;
        if (menuHadFocus) history.querySelector("summary").focus();
      }
      history.firstElementChild.textContent = label;
    }
  }
  for (const id of ["selection-payout-context", "recipients-context"]) {
    const el = $(id);
    if (el) { el.textContent = label; el.classList.toggle("hidden", !p); }
  }
}
export function renderActionState() {
  const b = document.querySelector('[data-action="create-payout"]');
  if (b) {
    const intent = state.payoutCreateIntent;
    const loading = state.loading.createPayout;
    const completed = state.payoutCreateCompleted;
    const needsHistory = intent?.uncertain && !intent.historyChecked;
    // Native disabling a pending submit would move keyboard focus to the document.
    b.disabled = !canUseApi();
    b.classList.toggle("hidden", completed);
    $("create-another").classList.toggle("hidden", !completed);
    b.tabIndex = completed || needsHistory ? -1 : 0;
    if (loading || completed || needsHistory) b.setAttribute("aria-disabled", "true");
    else b.removeAttribute("aria-disabled");
    b.textContent = loading ? "Создаём…" : intent ? "Повторить запрос" : "Создать выплату";
    if (intent && !loading) b.setAttribute("aria-describedby", "create-uncertain-note");
    else b.removeAttribute("aria-describedby");
    $("create-uncertain").classList.toggle("hidden", !intent || loading);
    $("create-uncertain-note").textContent = needsHistory
      ? "Сервер не подтвердил результат. Проверьте историю выплат перед повтором."
      : intent?.rejected
        ? "Сервер отклонил безопасный запрос. Проверьте историю выплат перед новой попыткой."
        : "Сервер не подтвердил результат. Проверьте историю. Если выплаты нет, повторите прежний запрос.";
    const checkHistory = $("create-check-history");
    checkHistory.classList.toggle("hidden", !intent);
    checkHistory.classList.toggle("button-primary", Boolean(needsHistory));
    checkHistory.classList.toggle("button-quiet", !needsHistory);
    document.querySelector('#create-uncertain [data-action="new-payout-intent"]').disabled = Boolean(needsHistory);
    for (const id of ["period-start", "period-end", "message-before", "message-after"]) {
      $(id).readOnly = Boolean(intent) || completed;
    }
  }
  const send = document.querySelector('[data-action="send-payout"]');
  const intent = pendingPayoutSend();
  const retrying = Boolean(intent?.retryStatus) && canUseApi();
  const canSend = canSendPayout();
  if (send) {
    const previewLoading = isPayoutPreviewLoading();
    const retryBusy = retrying && Boolean(intent.checking);
    // Keep the focused DOM button enabled while a retry is in flight.
    // The send handler guards against a second POST.
    send.disabled = !retrying && (!canSend || previewLoading);
    if (retrying && state.loading.sendPayout) send.setAttribute("aria-disabled", "true");
    else send.removeAttribute("aria-disabled");
    send.setAttribute("aria-busy", String(previewLoading || retryBusy));
    send.setAttribute("aria-describedby", retrying ? "selected-count send-retry-note" : "selected-count");
    send.textContent = retryBusy ? "Проверяем…"
      : retrying ? "Повторить запрос"
        : previewLoading ? "Сверяем…"
          : payoutSendMode() === "additional" ? "Дорассылать" : "Разослать";
    const note = $("send-retry-note");
    const text = intent?.retryStatus === "unavailable"
      ? "Результат первой рассылки неизвестен. Повтор с тем же составом сейчас недоступен. Проверьте историю выплат или обновите приложение."
      : "Результат первой рассылки неизвестен. Повтор с тем же подтверждённым составом не запустит её дважды.";
    note.classList.toggle("hidden", !retrying);
    if (note.textContent !== text) note.textContent = text;
  }
  $("selection-bar")?.classList.toggle(
    "hidden",
    state.activeMobileView !== "users" || !(canSend || retrying),
  );
}
export function renderPreview() {
  const n = $("message-count");
  if (n)
    n.textContent = `${countComposerMessage(state.composer)} / ${MAX_PAYOUT_MESSAGE_LENGTH}`;
  const p = $("preview");
  if (p) {
    const { messageBefore, messageAfter } = state.composer;
    const punctuation = messageAfter.match(/^[.,!?;:…]+/)?.[0] || "";
    const period = document.createElement("span");
    period.className = "preview-period";
    period.textContent = composerPeriodLabel(state.composer) + punctuation;
    p.replaceChildren(messageBefore, period, messageAfter.slice(punctuation.length));
  }
  const toggle = document.querySelector('[data-action="toggle-preview"]');
  if (toggle) toggle.setAttribute("aria-expanded", String(state.previewOpen));
}
function positionNotification() {
  const toast = $("toast");
  if (toast.classList.contains("hidden")) return;
  const focus = document.activeElement?.getBoundingClientRect();
  const rect = toast.getBoundingClientRect();
  const offset = parseFloat(toast.style.getPropertyValue("--toast-offset")) || 0;
  const top = rect.top - offset;
  const bottom = top + rect.height;
  let next = 0;
  if (focus?.width && focus.height && focus.left < rect.right && focus.right > rect.left &&
      focus.top < bottom && focus.bottom > top) {
    const viewport = window.visualViewport;
    const visibleTop = viewport?.offsetTop || 0;
    const visibleBottom = visibleTop + (viewport?.height || innerHeight);
    const below = focus.bottom + 8;
    const above = focus.top - 8 - rect.height;
    if (below + rect.height <= visibleBottom) next = below - top;
    else if (above >= visibleTop) next = above - top;
  }
  toast.style.setProperty("--toast-offset", `${next}px`);
}

export function bindNotificationPosition() {
  let frame = 0;
  const schedule = () => {
    if (frame || $("toast").classList.contains("hidden")) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      positionNotification();
    });
  };
  document.addEventListener("focusin", schedule);
  document.addEventListener("focusout", schedule);
  document.addEventListener("scroll", schedule, { capture: true, passive: true });
  window.addEventListener("resize", schedule);
  window.visualViewport?.addEventListener("resize", schedule);
  window.visualViewport?.addEventListener("scroll", schedule);
  new ResizeObserver(schedule).observe($("toast"));
}

export function renderNotifications() {
  const el = $("toast");
  if (!el) return;
  const n = state.notification;
  el.textContent = n?.message || "";
  el.className = n ? `toast toast-${n.kind}` : "toast hidden";
  el.setAttribute("role", n?.kind === "error" ? "alert" : "status");
  if (n) positionNotification();
}
