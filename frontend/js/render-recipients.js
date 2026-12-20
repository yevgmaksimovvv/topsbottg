import { $, PAYMENT_MARK_UNCONFIRMED, state } from "./store.js";
import { RECIPIENT_STATUS_LABELS } from "./constants.js";
import { paymentSnapshotText } from "./payment-details.js";
import { escapeHtml, formatTime } from "./utils.js";

const isProblem = (recipient) => recipient.status === "failed";
const isAwaiting = (recipient) => ["sent", "payment_required"].includes(recipient.status);
const matches = {
  all: () => true,
  payable: (recipient) => recipient.status === "payment_received",
  awaiting: isAwaiting,
  paid: (recipient) => recipient.status === "paid",
  problems: isProblem,
};

function statusClass(status) {
  if (status === "payment_received") return "badge-ready";
  if (status === "paid") return "badge-success";
  if (["pending", "sending", "sent", "payment_required"].includes(status))
    return "badge-warning";
  if (status === "failed" || status === "cancelled") return "badge-danger";
  return "";
}

function isUnpaid(recipient) {
  return !["paid", "cancelled"].includes(recipient.status);
}

function visibleRecipients(isFinal) {
  const match = isFinal && state.recipientFilter === "payable"
    ? isUnpaid : matches[state.recipientFilter] || matches.all;
  const attention = [];
  const waiting = [];
  const settled = [];
  for (const recipient of state.recipients) {
    if (!match(recipient)) continue;
    if (isProblem(recipient) || matches.payable(recipient)) attention.push(recipient);
    else if (isAwaiting(recipient) || ["pending", "sending"].includes(recipient.status)) waiting.push(recipient);
    else settled.push(recipient);
  }
  return [...attention, ...waiting, ...settled];
}

function snapshotWarning(id, copiedVersion, version) {
  if (copiedVersion != null && copiedVersion !== version)
    return "Реквизиты изменились после копирования. Если перевод уже выполнен, сначала сверьте операцию в банке. Для нового перевода скопируйте номер заново.";
  if (state.recipientSnapshotChecks.has(id))
    return "Реквизиты изменились. Скопируйте номер заново.";
  return "";
}

const retryTimeFormat = new Intl.DateTimeFormat("ru-RU", {
  day: "2-digit",
  month: "2-digit",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  timeZoneName: "short",
});

let retryDeadlineTimer;

export function canRetryRecipient(recipient, payoutStatus, now = Date.now()) {
  return ["sending", "partially_failed"].includes(payoutStatus) &&
    recipient?.status === "failed" && Number.isSafeInteger(recipient.delivery_retry_count) &&
    (recipient.failure_code === "local_error" ||
      (recipient.failure_code === "rate_limited" && Date.parse(recipient.retry_not_before) <= now));
}

function deliveryDetails(recipient, payoutIsFinal) {
  if (recipient.status === "failed") {
    switch (recipient.failure_code) {
      case "local_error":
        return "<p>Не удалось подготовить сообщение к отправке.</p>";
      case "rejected":
        return "<p>Telegram отклонил сообщение. Повтор недоступен.</p>";
      case "rate_limited": {
        const deadline = Date.parse(recipient.retry_not_before);
        if (Number.isFinite(deadline)) {
          const label = retryTimeFormat.format(Math.ceil(deadline / 1000) * 1000);
          const time = `<time datetime="${escapeHtml(recipient.retry_not_before)}">${escapeHtml(label)}</time>`;
          if (payoutIsFinal) {
            return `<p>Telegram ограничил отправку до ${time}. Повтор недоступен для закрытой выплаты.</p>`;
          }
          return `<p>Telegram ограничил отправку. Повтор возможен с ${time}.</p>`;
        }
        break;
      }
    }
    return "<p>Исход отправки неизвестен. Проверьте Telegram.</p>";
  }
  if (recipient.status === "payment_required")
    return "<p>Получатель ещё заполняет реквизиты.</p>";
  if (recipient.status === "sent" && recipient.sent_at)
    return "<p>Telegram принял сообщение.</p>";
  return "";
}

function recipientOperationMessage(id) {
  return state.unconfirmedPaymentMarks.has(Number(id))
    ? PAYMENT_MARK_UNCONFIRMED : state.recipientOperationError[id] || "";
}

function renderRow(recipient, payoutStatus, copiedVersion, retryAvailable) {
  const id = Number(recipient.id);
  const expanded = state.expandedRecipients.has(id);
  const payoutIsFinal = ["completed", "cancelled"].includes(payoutStatus);
  const ready = recipient.status === "payment_received";
  const label = ready && payoutIsFinal ? "Не оплачено" : RECIPIENT_STATUS_LABELS[recipient.status];
  const badge = ready && payoutIsFinal ? "" : statusClass(recipient.status);
  const header = `<button type="button" class="recipient-summary-line" data-expand-recipient="${id}" aria-expanded="${expanded}">
      <span class="recipient-name">${escapeHtml(recipient.full_name || "")}</span>
      <span class="badge ${badge}">${escapeHtml(label || "Неизвестный статус")}</span>
      <span aria-hidden="true">${expanded ? "⌃" : "⌄"}</span>
    </button>`;
  if (!expanded || !state.selectedPayoutDetail) return `<article class="recipient-row" data-recipient-row="${id}">${header}</article>`;
  const version = Number(recipient.payment_snapshot_version || 0);
  const details = paymentSnapshotText(recipient.payment_profile_snapshot);
  const openPayment = ready && ["sending", "sent", "partially_failed"].includes(payoutStatus);
  const waitingForSnapshot = openPayment && state.loading.recipients;
  const snapshotError = openPayment && (state.paymentStreamInterrupted || state.recipientsLoadError || state.recipientRefreshRequired[id]);
  const hasSnapshot = version > 0 && Boolean(details);
  const showActions = openPayment && hasSnapshot;
  const canAct = showActions && !waitingForSnapshot && !snapshotError;
  const operationError = recipientOperationMessage(id);
  const checkMessage = canAct ? snapshotWarning(id, copiedVersion, version) : "";
  const paidNote =
    recipient.status === "paid" && recipient.paid_note
      ? `<p>Примечание: ${escapeHtml(recipient.paid_note)}</p>`
      : "";
  const noSnapshot = !waitingForSnapshot && !snapshotError &&
    ((ready && !hasSnapshot) || (recipient.status === "paid" && !details));
  return `<article class="recipient-row" data-recipient-row="${id}">
    ${header}
    <div class="recipient-details" data-recipient-details="${id}">
      ${operationError ? `<p class="field-error" role="alert">${escapeHtml(operationError)}</p>` : ""}
      ${waitingForSnapshot ? '<p role="status">Обновляем реквизиты…</p>' : ""}
      ${snapshotError && state.paymentStreamInterrupted ? '<p role="status">Связь прервана. Сверим реквизиты после подключения. <button type="button" class="button button-quiet" data-action="reconnect-events">Подключиться снова</button></p>' : snapshotError ? `<p id="snapshot-check-${id}" role="status">Не удалось обновить реквизиты. <button type="button" class="button button-quiet" data-action="refresh-recipients">Повторить</button></p>` : ""}
      ${noSnapshot ? '<p>Реквизиты отсутствуют.</p>' : ""}
      ${details && !waitingForSnapshot && !snapshotError && !noSnapshot ? `<pre>${escapeHtml(details)}</pre>` : ""}
      ${checkMessage ? `<p id="snapshot-check-${id}" role="status">${escapeHtml(checkMessage)}</p>` : ""}
      ${deliveryDetails(recipient, payoutIsFinal)}${paidNote}
      ${Number.isSafeInteger(recipient.delivery_retry_count) && (recipient.status === "failed" || recipient.delivery_retry_count > 0) ? `<p>Повторов доставки: ${recipient.delivery_retry_count}</p>` : ""}
      ${retryAvailable || showActions ? `<div class="recipient-actions">
        ${retryAvailable ? `<button type="button" class="button button-quiet" data-action="retry-recipient" data-recipient-id="${id}" ${state.loading.retryRecipient || state.loading.recipients || state.recipientsLoadError ? "disabled" : ""}>Повторить отправку уведомления</button>` : ""}
        ${showActions ? `<button type="button" class="button button-quiet" data-copy-recipient="${id}" aria-disabled="${!canAct || state.loading.copyRecipientPhone}">Копировать телефон</button>` : ""}
      </div>` : ""}
      ${canAct ? `<div class="recipient-mark-paid"><button type="button" class="button button-quiet" data-action="mark-paid" data-recipient-id="${id}" ${(state.loading.markPaid && state.loadingRecipientId === id) ? "disabled" : ""}>Отметить выплаченным</button></div>` : ""}
    </div>
  </article>`;
}

export function renderRecipientsInto() {
  const root = $("recipients-list");
  if (!root) return;
  const scrollY = window.scrollY;
  const preview = !state.selectedPayoutDetail && state.loading.recipients;
  const payoutStatus = state.selectedPayoutDetail?.payout?.status ||
    (preview && state.payouts.find((row) => Number(row.id) === Number(state.selectedPayoutId))?.status) || "";
  const settled = ["completed", "cancelled"].includes(payoutStatus);
  const counts = { all: state.recipients.length, payable: 0, awaiting: 0, paid: 0, problems: 0 };
  for (const recipient of state.recipients) {
    if (settled ? isUnpaid(recipient) : matches.payable(recipient)) counts.payable++;
    if (matches.paid(recipient)) counts.paid++;
    else if (matches.awaiting(recipient)) counts.awaiting++;
    else if (matches.problems(recipient)) counts.problems++;
  }
  const summary = $("recipient-summary");
  if (summary) {
    const labels = {
      all: "Всего получателей",
      payable: settled ? "Не оплачено" : "Готовы к оплате",
      awaiting: "Ожидают",
      paid: "Выплачено",
      problems: "Проблемы",
    };
    for (const [key, count] of Object.entries(counts)) {
      let button = summary.querySelector(`[data-filter="${key}"]`);
      if (!button) {
        button = document.createElement("button");
        button.className = "stat";
        button.type = "button";
        button.dataset.filter = key;
        button.append(document.createElement("strong"), document.createElement("span"));
        summary.append(button);
      }
      if (button.firstElementChild.textContent !== String(count)) button.firstElementChild.textContent = String(count);
      if (button.lastElementChild.textContent !== labels[key]) button.lastElementChild.textContent = labels[key];
    }
  }
  document.querySelectorAll("[data-filter]").forEach((button) => {
    const active = button.dataset.filter === state.recipientFilter;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  });
  const stateLabel = $("recipients-state");
  const noPayout = !state.selectedPayoutId;
  $("recipient-summary")?.classList.toggle("hidden", noPayout);
  $("recipient-filters")?.classList.toggle("hidden", noPayout);
  root.classList.toggle("hidden", noPayout);
  if (stateLabel) {
    stateLabel.classList.toggle("is-empty", noPayout);
    if (noPayout) {
      if (!stateLabel.firstElementChild) {
        stateLabel.innerHTML = '<button type="button" class="button button-quiet" data-action="open-history">Открыть историю</button>';
      }
    } else {
      stateLabel.textContent = state.loading.recipients && !state.recipients.length
        ? "\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u0430 \u043f\u043e\u043b\u0443\u0447\u0430\u0442\u0435\u043b\u0435\u0439\u2026"
        : state.recipientsLoadError
          ? `\u041d\u0435 \u0443\u0434\u0430\u043b\u043e\u0441\u044c \u0437\u0430\u0433\u0440\u0443\u0437\u0438\u0442\u044c \u043f\u043e\u043b\u0443\u0447\u0430\u0442\u0435\u043b\u0435\u0439: ${state.recipientsLoadError}. \u041e\u0431\u043d\u043e\u0432\u0438\u0442\u0435 \u0440\u0430\u0437\u0434\u0435\u043b.`
          : !state.recipients.length
            ? "\u0423 \u044d\u0442\u043e\u0439 \u0432\u044b\u043f\u043b\u0430\u0442\u044b \u043f\u043e\u043a\u0430 \u043d\u0435\u0442 \u043f\u043e\u043b\u0443\u0447\u0430\u0442\u0435\u043b\u0435\u0439."
            : "";
    }
  }
  const payoutId = String(state.selectedPayoutId ?? "");
  const filter = state.recipientFilter;
  const rebuild =
    root.dataset.renderPayoutId !== payoutId ||
    root.dataset.renderFilter !== filter;
  if (rebuild) root.replaceChildren();

  const recipients = visibleRecipients(settled);
  const now = Date.now();
  let nextRetry = Infinity;
  clearTimeout(retryDeadlineTimer);
  const wanted = new Set(recipients.map((recipient) => String(Number(recipient.id))));
  for (const row of [...root.querySelectorAll(":scope > [data-recipient-row]")]) {
    if (!wanted.has(row.dataset.recipientRow)) row.remove();
  }

  const existingRows = new Map(
    [...root.querySelectorAll(":scope > [data-recipient-row]")]
      .map((row) => [row.dataset.recipientRow, row]),
  );
  recipients.forEach((recipient, index) => {
    const id = String(Number(recipient.id));
    let row = existingRows.get(id);
    const expanded = state.expandedRecipients.has(Number(id));
    const retryAvailable = !preview && canRetryRecipient(recipient, payoutStatus, now);
    if (!retryAvailable && canRetryRecipient(recipient, payoutStatus, Infinity)) {
      nextRetry = Math.min(nextRetry, Date.parse(recipient.retry_not_before));
    }
    const lastCopy = state.lastCopiedRecipientSnapshot;
    const copiedVersion = lastCopy?.recipientId === Number(id) ? lastCopy.version : undefined;
    const signature = JSON.stringify({
      recipient: expanded ? recipient : [recipient.full_name, recipient.status],
      payoutStatus,
      expanded,
      operationError: recipientOperationMessage(id),
      refreshRequired: state.recipientRefreshRequired[id],
      snapshotCheck: expanded && state.recipientSnapshotChecks.get(Number(id)),
      copiedVersion: expanded && copiedVersion,
      streamInterrupted: expanded && state.paymentStreamInterrupted,
      preview: expanded && preview,
      snapshotLoading: expanded && state.loading.recipients,
      copyLoading: expanded && state.loading.copyRecipientPhone,
      snapshotLoadError: expanded && state.recipientsLoadError,
      retryAvailable,
      retryDisabled: retryAvailable && Boolean(state.loading.retryRecipient || state.loading.recipients || state.recipientsLoadError),
      markPaidLoading:
        state.loading.markPaid && state.loadingRecipientId === Number(id),
    });
    if (!row) {
      const template = document.createElement("template");
      template.innerHTML = renderRow(recipient, payoutStatus, copiedVersion, retryAvailable);
      row = template.content.firstElementChild;
      root.append(row);
    } else if (row.dataset.renderSignature !== signature) {
      const active = row.contains(document.activeElement)
        ? document.activeElement
        : null;
      const focusKey = active
        ? [...active.attributes]
            .filter((attribute) => attribute.name.startsWith("data-"))
            .map((attribute) => [attribute.name, attribute.value])
        : [];
      const selection =
        active && "selectionStart" in active
          ? [active.selectionStart, active.selectionEnd]
          : null;
      const markup = renderRow(recipient, payoutStatus, copiedVersion, retryAvailable);
      row.innerHTML = markup.slice(markup.indexOf(">") + 1, markup.lastIndexOf("</article>"));
      if (focusKey.length) {
        const selector = focusKey
          .map(([name, value]) => `[${name}="${CSS.escape(value)}"]`)
          .join("");
        const replacement = row.querySelector(selector);
        (replacement || row.querySelector("[data-expand-recipient]"))?.focus({ preventScroll: true });
        if (selection && replacement && "setSelectionRange" in replacement)
          replacement.setSelectionRange(...selection);
      }
    }
    row.dataset.renderSignature = signature;
    const current = root.children[index];
    if (current !== row) root.insertBefore(row, current || null);
  });
  if (Number.isFinite(nextRetry)) {
    retryDeadlineTimer = setTimeout(renderRecipients, Math.min(nextRetry - now, 2_147_483_647));
  }
  root.dataset.renderPayoutId = payoutId;
  root.dataset.renderFilter = filter;
  if (state.activeMobileView === "recipients" && window.scrollY !== scrollY)
    window.scrollTo({ top: scrollY, behavior: "instant" });
}

export function renderRecipients() {
  renderRecipientsInto();
}
