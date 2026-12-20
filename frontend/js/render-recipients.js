import { $, PAYMENT_MARK_UNCONFIRMED, state } from "./store.js";
import { RECIPIENT_STATUS_LABELS } from "./constants.js";
import { paymentSnapshotText } from "./payment-details.js";
import { escapeHtml, formatTime } from "./utils.js";

const isProblem = (recipient) =>
  ["failed", "payment_required"].includes(recipient.status);

function statusClass(status) {
  if (status === "payment_received") return "badge-ready";
  if (status === "paid") return "badge-success";
  if (["pending", "sending", "sent", "payment_required"].includes(status))
    return "badge-warning";
  if (status === "failed" || status === "cancelled") return "badge-danger";
  return "";
}

function visibleRecipients() {
  const filtered = state.recipients
    .map((recipient, index) => ({ recipient, index }))
    .filter(({ recipient }) => {
      if (state.recipientFilter === "payable")
        return recipient.status === "payment_received";
      if (state.recipientFilter === "paid") return recipient.status === "paid";
      if (state.recipientFilter === "problems") return isProblem(recipient);
      return true;
    });
  const priority = (status) => {
    if (["payment_required", "payment_received", "failed"].includes(status))
      return 0;
    if (["pending", "sending", "sent"].includes(status)) return 1;
    return 2;
  };
  filtered.sort(
    (a, b) =>
      priority(a.recipient.status) - priority(b.recipient.status) ||
      a.index - b.index,
  );
  return filtered.map(({ recipient }) => recipient);
}

function snapshotCheckMessage(check, version, copiedVersion, operationError) {
  if (copiedVersion != null && copiedVersion !== version)
    return "Реквизиты изменились после копирования. Скопированный номер мог устареть.";
  if (check?.failed || state.recipientsLoadError)
    return "Не удалось сверить реквизиты с сервером. Актуальность не подтверждена.";
  if (check?.checkedVersion != null) {
    if (check.checkedVersion !== version || check.comparedVersion !== version)
      return "Реквизиты изменились. Сверьте обновлённые данные.";
    return "Версия совпала на момент сверки. Реквизиты могут измениться позже.";
  }
  return operationError
    ? "Загрузите реквизиты с сервера для сверки с переводом."
    : "Сверьте реквизиты с сервером непосредственно перед переводом.";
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
  if (recipient.sent_at && ["sent", "payment_required"].includes(recipient.status))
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
  const details = paymentSnapshotText(recipient.payment_profile_snapshot);
  const canMarkPaid =
    recipient.status === "payment_received" &&
    !["draft", "completed", "cancelled"].includes(payoutStatus) &&
    !state.recipientRefreshRequired[id];
  const operationError = recipientOperationMessage(id);
  const payoutIsFinal = ["completed", "cancelled"].includes(payoutStatus);
  const canCheckSnapshot = recipient.status === "payment_received" &&
    !["draft", "completed", "cancelled"].includes(payoutStatus);
  const check = state.recipientSnapshotChecks.get(id);
  const checkMessage = snapshotCheckMessage(check, Number(recipient.payment_snapshot_version || 0), copiedVersion, operationError);
  const paidNote =
    recipient.status === "paid" && recipient.paid_note
      ? `<p>Примечание: ${escapeHtml(recipient.paid_note)}</p>`
      : "";
  const noSnapshot =
    !details && ["payment_received", "paid"].includes(recipient.status)
      ? "<p>Снимок платёжных данных не сохранён.</p>"
      : "";
  return `<article class="recipient-row" data-recipient-row="${id}">
    <button type="button" class="recipient-summary-line" data-expand-recipient="${id}" aria-expanded="${expanded}">
      <span class="recipient-name">${escapeHtml(recipient.full_name || "")}</span>
      <span class="badge ${statusClass(recipient.status)}">${escapeHtml(RECIPIENT_STATUS_LABELS[recipient.status] || "Неизвестный статус")}</span>
      <span aria-hidden="true">${expanded ? "⌃" : "⌄"}</span>
    </button>
    <div class="recipient-details${expanded ? "" : " hidden"}" data-recipient-details="${id}">
      ${Number(recipient.payment_snapshot_version || 0) > 1 ? `<p class="snapshot-updated">\u0420\u0435\u043a\u0432\u0438\u0437\u0438\u0442\u044b \u043e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u044b${recipient.payment_snapshot_updated_at ? ` \u00b7 ${escapeHtml(formatTime(recipient.payment_snapshot_updated_at))}` : ""}</p>` : ""}
      ${operationError ? `<p class="field-error" role="alert">${escapeHtml(operationError)}</p>` : ""}
      ${details ? `<pre>${escapeHtml(details)}</pre>` : ""}
      ${deliveryDetails(recipient, payoutIsFinal)}${paidNote}${noSnapshot}
      ${Number.isSafeInteger(recipient.delivery_retry_count) && (recipient.status === "failed" || recipient.delivery_retry_count > 0) ? `<p>Повторов доставки: ${recipient.delivery_retry_count}</p>` : ""}
      <div class="recipient-actions">
        ${retryAvailable ? `<button type="button" class="button button-quiet" data-action="retry-recipient" data-recipient-id="${id}" ${state.loading.retryRecipient || state.loading.recipients || state.recipientsLoadError ? "disabled" : ""}>Повторить отправку уведомления</button>` : ""}
        ${details ? `<button type="button" class="button button-quiet" data-copy-recipient="${id}" aria-disabled="${state.loading.copyRecipientPhone}">Копировать телефон</button>` : ""}
        ${canCheckSnapshot ? `<button type="button" class="button button-quiet" data-action="check-recipient-snapshot" data-recipient-id="${id}" aria-describedby="snapshot-check-${id}" aria-disabled="${state.loading.recipients}">Сверить реквизиты</button>` : ""}
      </div>
      ${canCheckSnapshot ? `<p id="snapshot-check-${id}" role="status">${state.loading.recipients ? "Загрузка реквизитов…" : escapeHtml(checkMessage)}</p>` : ""}
      ${canMarkPaid ? `<div class="recipient-mark-paid"><button type="button" class="button button-quiet" data-action="mark-paid" data-recipient-id="${id}" ${(state.loading.markPaid && state.loadingRecipientId === id) || state.loading.recipients ||
        state.recipientsLoadError ? "disabled" : ""}>Отметить выплаченным</button></div>` : ""}
    </div>
  </article>`;
}

export function renderRecipientsInto() {
  const root = $("recipients-list");
  if (!root) return;
  const scrollY = window.scrollY;
  const counts = {
    all: state.recipients.length,
    payable: state.recipients.filter(
      (recipient) => recipient.status === "payment_received",
    ).length,
    paid: state.recipients.filter((recipient) => recipient.status === "paid")
      .length,
    problems: state.recipients.filter(isProblem).length,
  };
  const summary = $("recipient-summary");
  const labels = { all: "\u0412\u0441\u0435\u0433\u043e \u043f\u043e\u043b\u0443\u0447\u0430\u0442\u0435\u043b\u0435\u0439", payable: "\u0413\u043e\u0442\u043e\u0432 \u043a \u043e\u043f\u043b\u0430\u0442\u0435", paid: "\u0412\u044b\u043f\u043b\u0430\u0447\u0435\u043d\u043e", problems: "\u041f\u0440\u043e\u0431\u043b\u0435\u043c\u044b" };
  if (summary) {
    summary.innerHTML = Object.entries(counts)
      .map(
        ([key, count]) =>
          `<div class="stat"><strong>${count}</strong><span>${labels[key]}</span></div>`,
      )
      .join("");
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
  const payoutStatus = state.selectedPayoutDetail?.payout?.status || "";
  const payoutId = String(state.selectedPayoutId ?? "");
  const filter = state.recipientFilter;
  const rebuild =
    root.dataset.renderPayoutId !== payoutId ||
    root.dataset.renderFilter !== filter;
  if (rebuild) root.replaceChildren();

  const recipients = visibleRecipients();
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
    const retryAvailable = canRetryRecipient(recipient, payoutStatus, now);
    if (!retryAvailable && canRetryRecipient(recipient, payoutStatus, Infinity)) {
      nextRetry = Math.min(nextRetry, Date.parse(recipient.retry_not_before));
    }
    const lastCopy = state.lastCopiedRecipientSnapshot;
    const copiedVersion = lastCopy?.recipientId === Number(id) ? lastCopy.version : undefined;
    const signature = JSON.stringify({
      recipient,
      payoutStatus,
      expanded,
      operationError: recipientOperationMessage(id),
      refreshRequired: state.recipientRefreshRequired[id],
      snapshotCheck: expanded && state.recipientSnapshotChecks.get(Number(id)),
      copiedVersion: expanded && copiedVersion,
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
        replacement?.focus();
        if (selection && replacement && "setSelectionRange" in replacement)
          replacement.setSelectionRange(...selection);
      }
    }
    row.querySelector("[data-expand-recipient]")?.setAttribute(
      "aria-expanded",
      String(state.expandedRecipients.has(Number(id))),
    );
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
