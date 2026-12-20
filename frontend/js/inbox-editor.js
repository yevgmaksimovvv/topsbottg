import { isUnconfirmedWrite } from "./api.js";
import { fileSize, MAX_ATTACHMENT_BYTES, MAX_PHOTO_BYTES } from "./inbox-attachments.js";
import { el, label, status } from "./inbox-dom.js";

const key = () => window.crypto?.randomUUID?.() || String(Date.now()) + "-" + Math.random().toString(36).slice(2);
const PHOTO_TYPES = new Set(["image/jpeg", "image/png"]);
const FILE_TYPES = new Set([
  "application/pdf", "application/zip", "text/plain",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  ...PHOTO_TYPES, "audio/ogg",
]);
const fileKind = (file) => PHOTO_TYPES.has(file.type) ? "photo" :
  file.type === "audio/ogg" ? "voice" : "document";

export function createInboxEditor({ getView, isOpen, handleRequestError, loadMessages, renderHistory, addMessage }) {
  const draft = {
    replyTo: null,
    viewGeneration: 0,
    sending: new Map(),
    pendingSends: new Map(),
    replacedRetries: new Set(),
    sentFiles: new Map(),
    retryReview: null,
    sendFeedbackOwners: new Map(),
    edit: 0,
    file: null,
    submittedFile: null,
  };
  let sessionGeneration = 0;

  function renderReply() {
    const node = el("inbox-reply");
    if (!node) return;
    node.replaceChildren();
    if (draft.replyTo == null) return;
    const message = getView().messages.find((item) => item.id === draft.replyTo);
    const line = document.createElement("span");
    line.textContent = "Ответ на: " + (message?.text || message?.caption || "сообщение").slice(0, 90);
    const button = document.createElement("button");
    button.type = "button";
    button.id = "inbox-clear-reply";
    button.textContent = "×";
    button.setAttribute("aria-label", "Отменить ответ");
    node.append(line, button);
  }

  function renderFilePreview() {
    const preview = el("inbox-file-preview");
    if (!preview) return;
    if (!draft.file) {
      preview.hidden = true;
      preview.replaceChildren();
      status("inbox-file-status", "");
      return;
    }
    const { file, kind } = draft.file;
    const name = document.createElement("span");
    name.textContent = (kind === "photo" ? "Фото: " : kind === "voice" ? "Голосовое: " : "Файл: ") +
      file.name + " · " + fileSize(file.size, kind, maxUploadBytes(kind));
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "×";
    remove.setAttribute("aria-label", "Убрать вложение");
    remove.id = "inbox-remove-file";
    preview.replaceChildren(name, remove);
    preview.hidden = false;
  }

  function leave() {
    ++draft.viewGeneration;
    el("inbox-retry-dialog")?.close();
    clearRetryReview();
    sendFeedback("inbox-compose-status", "");
    sendFeedback("inbox-retry-status", "");
    draft.replyTo = null;
    draft.file = null;
    draft.submittedFile = null;
    el("inbox-file").value = "";
    el("inbox-text").value = "";
    resizeComposer();
    sync();
    renderFilePreview();
  }

  function sendFeedback(node, message, pending = null) {
    status(node, message);
    if (pending) draft.sendFeedbackOwners.set(node, pending);
    else draft.sendFeedbackOwners.delete(node);
  }

  function retryTaken(message) {
    return draft.replacedRetries.has(message.id) ||
      [...draft.pendingSends.values()].some((row) => row._retryOf === message.id);
  }

  function replacementFocus(from, to) {
    const active = document.activeElement;
    return active?.closest("[data-inbox-message]")?.dataset.inboxMessage === String(from)
      ? { from: active, to } : null;
  }

  function acceptPending(pending, message) {
    draft.pendingSends.delete(pending._sendRequest.idempotency_key);
    pending._accepted = true;
    for (const [node, owner] of draft.sendFeedbackOwners) {
      if (owner === pending) sendFeedback(node, "");
    }
    if (pending._retryOf != null) draft.replacedRetries.add(pending._retryOf);
    // Keep a small window of local uploads available if Telegram later rejects one.
    if (pending._sendRequest.file && message.delivery_status !== "sent") {
      draft.sentFiles.set(message.id, pending._sendRequest.file);
      if (draft.sentFiles.size > 3) draft.sentFiles.delete(draft.sentFiles.keys().next().value);
    }
    if (pending._retryOf != null) draft.sentFiles.delete(pending._retryOf);
    return replacementFocus(pending.id, message.id);
  }

  function clearSubmittedFile(pending, draftEdit) {
    if (draft.submittedFile !== pending || draft.edit !== draftEdit) return;
    draft.file = null;
    draft.submittedFile = null;
    el("inbox-file").value = "";
    el("inbox-text").value = "";
    draft.replyTo = null;
    resizeComposer();
    renderFilePreview();
  }

  async function deliverPending(pending, { draftEdit = null, retry = false, retryFrom = null } = {}) {
    const id = pending.conversation_id;
    const { client, conversation } = getView();
    if (!client || conversation?.id !== id || draft.sending.has(id) || pending._accepted) return;
    const session = sessionGeneration;
    const scope = draft.viewGeneration;
    const sameSession = () => session === sessionGeneration && client === getView().client;
    const sameConversation = () => sameSession() && getView().conversation?.id === id && isOpen();
    const isCurrent = () => sameConversation() && draft.viewGeneration === scope;
    const request = pending._sendRequest;
    const needsCheck = pending.delivery_status === "unconfirmed";
    const feedback = retry && !needsCheck ? "inbox-retry-status" : "inbox-compose-status";
    if (!retry && draftEdit != null) pending._draftEdit = draftEdit;
    draft.sending.set(id, pending);
    pending.delivery_status = "sending";
    renderHistory({ retryFocus: retryFrom == null ? null : replacementFocus(retryFrom, pending.id) });
    let accepted = false;
    let retryFocus = null;
    try {
      if (needsCheck) {
        const loaded = await loadMessages({ refresh: true });
        if (pending._accepted) {
          if (isCurrent() && draftEdit != null) clearSubmittedFile(pending, draftEdit);
          return;
        }
        if (!loaded || !isCurrent()) {
          pending.delivery_status = "unconfirmed";
          if (isCurrent()) sendFeedback(feedback,
            "Не удалось сверить историю. Проверьте соединение и повторите сверку.", pending);
          return;
        }
      }
      const { message } = request.file ? await client.upload(id, request) : await client.send(id, request);
      if (!sameSession()) return;
      if (pending._accepted) {
        if (isCurrent() && draftEdit != null) clearSubmittedFile(pending, draftEdit);
        return;
      }
      if (!Number.isSafeInteger(message?.id)) throw new Error();
      if (isCurrent()) {
        // An SSE snapshot may already have a newer delivery status than the POST.
        const snapshot = getView().messages.find((row) => row.id === message.id);
        retryFocus = acceptPending(pending, snapshot ?? message);
        if (!snapshot) addMessage(message);
        if (draftEdit != null) clearSubmittedFile(pending, draftEdit);
      } else {
        acceptPending(pending, message);
      }
      accepted = true;
    } catch (error) {
      if (!sameSession() || handleRequestError(error) || pending._accepted) return;
      const uncertain = isUnconfirmedWrite(error);
      pending.delivery_status = uncertain ? "unconfirmed" : "failed";
      pending._replyUnavailable = error?.status === 404 && request.reply_to_message_id != null;
      if (!isCurrent()) {
        // A late failure must not paint an error in a view opened after the send.
        pending._hiddenScope = draft.viewGeneration;
        return;
      }
      const message = pending._replyUnavailable
        ? "Исходная цитата недоступна. Выберите действие у сообщения."
        : uncertain ? "Сервер не подтвердил отправку. Сверьте историю через кнопку под этим сообщением."
          : error.message;
      sendFeedback(feedback, message, pending);
    } finally {
      if (draft.sending.get(id) === pending) draft.sending.delete(id);
      if (sameConversation()) {
        if (!isCurrent() && accepted) void loadMessages({ refresh: true });
        else {
          renderHistory({ retryFocus });
          const active = document.activeElement;
          if (needsCheck && isCurrent() && active?.dataset.inboxMessage === pending.id) {
            active.querySelector("[data-inbox-retry]")?.focus({ preventScroll: true });
          }
        }
      }
    }
  }

  function resizeComposer() {
    const field = el("inbox-text");
    if (!field) return;
    field.style.height = "44px";
    field.style.height = Math.min(140, Math.max(44, field.scrollHeight)) + "px";
  }

  function normalizedFile(file) {
    if (file.type) return file;
    const ext = file.name.split(".").at(-1)?.toLowerCase();
    const mimes = {
      jpg: "image/jpeg", jpeg: "image/jpeg", png: "image/png",
      pdf: "application/pdf", zip: "application/zip", txt: "text/plain",
      docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
      xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
      pptx: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
      ogg: "audio/ogg", oga: "audio/ogg",
    };
    return mimes[ext] ? new File([file], file.name, { type: mimes[ext] }) : file;
  }

  function maxUploadBytes(kind) {
    return kind === "photo" ? MAX_PHOTO_BYTES : MAX_ATTACHMENT_BYTES;
  }

  function fileTooLargeText(kind) {
    return kind === "photo"
      ? "Фото превышает 10 МиБ. Выберите файл меньшего размера."
      : "Файл превышает 20 МБ. Выберите файл меньшего размера.";
  }

  function attachmentProblem(file, kind, caption) {
    if (file.size > maxUploadBytes(kind)) return fileTooLargeText(kind);
    if (!FILE_TYPES.has(file.type) || fileKind(file) !== kind)
      return "Выберите файл того же типа. Этот формат не подходит.";
    if (!file.size) return "Файл пуст.";
    if (caption.length > 1024) return "Подпись не должна превышать 1024 символа.";
    return "";
  }

  function chooseAttachment(file) {
    ++draft.edit;
    const normalized = file ? normalizedFile(file) : null;
    draft.file = normalized ? { file: normalized, kind: fileKind(normalized) } : null;
    draft.submittedFile = null;
    renderFilePreview();
    status("inbox-file-status", normalized ? attachmentProblem(normalized, draft.file.kind, "") : "");
  }

  function pendingSend(payload, retryOf = null) {
    const request = Object.freeze({ ...payload, idempotency_key: key() });
    const { file, kind = "text", caption = null, text = null } = request;
    const pending = {
      id: "pending-" + request.idempotency_key,
      conversation_id: getView().conversation.id,
      direction: "outgoing",
      kind, text, caption,
      created_at: new Date().toISOString(),
      delivery_status: "queued",
      attachment: file ? { kind, filename: file.name, size: file.size, available: false } : null,
      _sendRequest: request,
      _retryOf: retryOf,
    };
    draft.pendingSends.set(request.idempotency_key, pending);
    return pending;
  }

  function sendAttachment(caption, replyTo) {
    const { file, kind } = draft.file;
    const problem = attachmentProblem(file, kind, caption);
    if (problem) {
      status("inbox-file-status", problem);
      return;
    }
    const old = draft.submittedFile;
    if (old && old._sendRequest.file === file && old._sendRequest.caption === caption &&
        old._sendRequest.reply_to_message_id === replyTo) {
      if (old._accepted) {
        sendFeedback("inbox-compose-status", "Это вложение уже принято к отправке. Проверьте его в истории.");
      } else if (old._replyUnavailable) {
        reviewRetry(old);
      } else if (old.delivery_status === "unconfirmed") {
        sendFeedback("inbox-compose-status", "Сверьте историю через кнопку под этим вложением.", old);
      } else {
        sendFeedback("inbox-compose-status", "Проверьте подпись, вложение или цитату перед отправкой.");
      }
      return;
    }
    const pending = pendingSend({ file, kind, caption, reply_to_message_id: replyTo });
    draft.submittedFile = pending;
    status("inbox-file-status", "");
    void deliverPending(pending, { draftEdit: draft.edit });
  }

  function sendMessage(textValue, replyTo) {
    if (!textValue.trim()) return;
    const unconfirmed = [...draft.pendingSends.values()].find((item) =>
      item.conversation_id === getView().conversation.id && item.delivery_status === "unconfirmed" &&
      item._sendRequest.text === textValue && (item._sendRequest.reply_to_message_id ?? null) === replyTo);
    if (unconfirmed) {
      delete unconfirmed._hiddenScope;
      sendFeedback("inbox-compose-status", "Сверьте историю через кнопку под этим сообщением.", unconfirmed);
      renderHistory();
      return;
    }
    const pending = pendingSend({ text: textValue, reply_to_message_id: replyTo });
    el("inbox-text").value = "";
    resizeComposer();
    draft.replyTo = null;
    void deliverPending(pending);
  }

  function clearRetryReview() {
    draft.retryReview = null;
    for (const id of ["recipient", "body", "quote", "original-file", "file-status"]) {
      status("inbox-retry-" + id, "");
    }
    const file = el("inbox-retry-file");
    file.value = "";
    file.removeAttribute("accept");
    el("inbox-retry-file-label").hidden = true;
    el("inbox-retry-file-status").hidden = true;
    el("inbox-retry-uncertain").hidden = true;
    const confirm = el("inbox-retry-confirm");
    confirm.textContent = "Отправить заново";
    confirm.disabled = true;
    confirm.removeAttribute("aria-describedby");
    el("inbox-retry-dialog").removeAttribute("aria-describedby");
  }

  function closeRetryReview() {
    const review = draft.retryReview;
    el("inbox-retry-dialog").close();
    clearRetryReview();
    if (!review || review.scope !== draft.viewGeneration || !isOpen() ||
        document.activeElement?.closest("#inbox-history-screen")) return;
    const row = el("inbox-messages")?.querySelector(
      '[data-inbox-message="' + CSS.escape(String(review.message.id)) + '"]');
    (row?.querySelector("[data-inbox-retry]") ?? row ?? el("inbox-history"))?.focus({ preventScroll: true });
  }

  function retryPayload(review) {
    const reply_to_message_id = review.withoutQuote ? null : review.replyId;
    return review.message.kind === "text"
      ? { text: review.message.text, reply_to_message_id }
      : { file: review.file, kind: review.message.kind, caption: review.message.caption ?? "", reply_to_message_id };
  }

  function sendReviewedRetry(review) {
    const { message } = review;
    const previous = message._sendRequest;
    if (previous) draft.pendingSends.delete(previous.idempotency_key);
    const pending = pendingSend(retryPayload(review), previous ? message._retryOf : message.id);
    if (draft.submittedFile === message) draft.submittedFile = pending;
    for (const [node, owner] of draft.sendFeedbackOwners) {
      if (owner === message) draft.sendFeedbackOwners.set(node, pending);
    }
    void deliverPending(pending, { retry: true, retryFrom: message.id });
  }

  function reviewRetry(message) {
    const { conversation, messages } = getView();
    if (!conversation || draft.sending.has(conversation.id) ||
        draft.retryReview || retryTaken(message)) return;
    const request = message._sendRequest;
    if (message.delivery_status === "unconfirmed") {
      const draftEdit = draft.submittedFile === message && message._draftEdit === draft.edit
        ? draft.edit : null;
      void deliverPending(message, { retry: true, draftEdit });
      return;
    }
    const telegramReply = message.reply_to_telegram_message_id;
    // Older history responses omit the local target even for failed replies.
    const unknownQuote = !request && !Object.hasOwn(message, "reply_to_message_id") && telegramReply == null;
    const replyId = request?.reply_to_message_id ?? message.reply_to_message_id ??
      (telegramReply == null ? null : messages.find((row) => row.telegram_message_id === telegramReply)?.id);
    const quoted = messages.find((row) => row.id === replyId);
    const withoutQuote = unknownQuote || message._replyUnavailable || message.delivery_error_code === "reply_unavailable" ||
      (telegramReply != null && replyId == null) ||
      (quoted?.delivery_status === "failed" && quoted.telegram_message_id == null);
    const file = request?.file ?? draft.sentFiles.get(message.id) ?? null;
    const needsFile = message.kind !== "text" && !file;
    const review = { message, file, needsFile, replyId, withoutQuote, scope: draft.viewGeneration };
    if (!needsFile && !withoutQuote && !message.delivery_outcome_uncertain) {
      sendReviewedRetry(review);
      return;
    }
    draft.retryReview = review;
    status("inbox-retry-recipient", "Получатель: " + label(conversation.user));
    status("inbox-retry-body", message.kind === "text" ? message.text : "Подпись: " + (message.caption || "без подписи"));
    const quoteDescription = unknownQuote ? "Старая версия истории не сообщает, была ли цитата." :
      withoutQuote ? "Исходная цитата недоступна." : replyId != null
        ? "Цитата: " + (quoted?.text || quoted?.caption || "исходное сообщение") : "Без цитаты";
    status("inbox-retry-quote", quoteDescription);
    const fileInput = el("inbox-retry-file");
    fileInput.accept = el("inbox-file").accept;
    el("inbox-retry-file-label").hidden = !needsFile;
    const originalName = message.attachment?.filename;
    status("inbox-retry-original-file", originalName ? "Выберите файл. Исходный: " + originalName : "Выберите исходный файл");
    el("inbox-retry-file-status").hidden = !file;
    status("inbox-retry-file-status", file ? "Файл: " + file.name : "");
    el("inbox-retry-uncertain").hidden = !message.delivery_outcome_uncertain;
    const confirm = el("inbox-retry-confirm");
    confirm.textContent = withoutQuote ? "Отправить без цитаты" : "Отправить заново";
    confirm.disabled = needsFile;
    const retryDialog = el("inbox-retry-dialog");
    const description = message.delivery_outcome_uncertain
      ? "inbox-retry-quote inbox-retry-uncertain" : "inbox-retry-quote";
    retryDialog.setAttribute("aria-describedby", description);
    confirm.setAttribute("aria-describedby", "inbox-retry-recipient " + description);
    retryDialog.showModal();
  }


  function reconcilePage(page, actorId, conversationId) {
    let retryFocus = null;
    for (const row of page) {
      if (row.delivery_status === "sent") draft.sentFiles.delete(row.id);
      // History exposes own_request_key only when the authenticated reader owns the request.
      if (row.direction !== "outgoing" || row.author_admin_telegram_id == null ||
          (actorId != null && row.author_admin_telegram_id !== actorId) ||
          !["queued", "sending", "sent", "failed"].includes(row.delivery_status)) continue;
      const attempt = draft.pendingSends.get(row.own_request_key);
      if (attempt?.conversation_id === conversationId && row.conversation_id === conversationId) {
        retryFocus = acceptPending(attempt, row) ?? retryFocus;
      }
    }
    return retryFocus;
  }

  function pendingInHistory() {
    const id = getView().conversation?.id;
    return [...draft.pendingSends.values()].filter((row) =>
      row.conversation_id === id && row._hiddenScope !== draft.viewGeneration);
  }

  function replyTo(id) {
    const message = getView().messages.find((item) => String(item.id) === id);
    if (!message || !Number.isInteger(Number(message.id))) return;
    ++draft.edit;
    draft.replyTo = Number(message.id);
    renderReply();
    el("inbox-text").focus();
  }

  function retry(id) {
    const message = draft.pendingSends.get(id.slice("pending-".length)) ??
      getView().messages.find((item) => String(item.id) === id);
    if (message && ["failed", "unconfirmed"].includes(message.delivery_status)) reviewRetry(message);
  }

  function sync() {
    el("inbox-send").disabled = draft.sending.has(getView().conversation?.id);
    renderReply();
  }

  function resetSession() {
    ++sessionGeneration;
    draft.sending.clear();
    draft.pendingSends.clear();
    draft.replacedRetries.clear();
    draft.sentFiles.clear();
    leave();
  }

  function bind() {
    el("inbox-reply")?.addEventListener("click", (event) => {
      if (!event.target.closest("#inbox-clear-reply")) return;
      ++draft.edit;
      draft.replyTo = null;
      renderReply();
      el("inbox-text").focus();
    });
    el("inbox-text")?.addEventListener("input", () => {
      ++draft.edit;
      resizeComposer();
    });
    el("inbox-retry-dialog")?.addEventListener("cancel", (event) => {
      event.preventDefault();
      closeRetryReview();
    });
    el("inbox-retry-cancel")?.addEventListener("click", closeRetryReview);
    el("inbox-retry-file")?.addEventListener("change", (event) => {
      const review = draft.retryReview;
      if (!review) return;
      const selected = event.target.files?.[0];
      const file = selected ? normalizedFile(selected) : null;
      const error = file ? attachmentProblem(file, review.message.kind, review.message.caption ?? "") : "";
      review.file = error ? null : file;
      el("inbox-retry-confirm").disabled = !review.file;
      el("inbox-retry-file-status").hidden = !file;
      status("inbox-retry-file-status", error || (file ? "Выбран файл: " + file.name : ""));
    });
    el("inbox-retry-form")?.addEventListener("submit", (event) => {
      event.preventDefault();
      const review = draft.retryReview;
      if (!review || review.scope !== draft.viewGeneration || draft.sending.has(getView().conversation?.id) ||
          (review.needsFile && !review.file)) return;
      const source = review.message;
      const latest = getView().messages.find((row) => row.id === source.id);
      // Delivery can change while the confirmation is open.
      const stillFailed = source._sendRequest ? draft.pendingSends.has(source._sendRequest.idempotency_key)
        : latest?.delivery_status === "failed" && !retryTaken(source);
      closeRetryReview();
      if (stillFailed) sendReviewedRetry(review);
      else sendFeedback("inbox-retry-status", "Состояние сообщения изменилось. Проверьте историю.");
    });
    el("inbox-file")?.addEventListener("change", (event) => {
      chooseAttachment(event.target.files?.[0] || null);
    });
    el("inbox-file-preview")?.addEventListener("click", (event) => {
      if (!event.target.closest("#inbox-remove-file")) return;
      ++draft.edit;
      draft.file = null;
      draft.submittedFile = null;
      el("inbox-file").value = "";
      renderFilePreview();
    });
    el("inbox-composer")?.addEventListener("submit", (event) => {
      event.preventDefault();
      const { client, conversation } = getView();
      if (!client || !conversation || draft.sending.has(conversation.id)) return;
      sendFeedback("inbox-compose-status", "");
      if (draft.file) sendAttachment(el("inbox-text").value, draft.replyTo);
      else sendMessage(el("inbox-text").value, draft.replyTo);
    });
  }
  return {
    bind, leave, pendingInHistory, reconcilePage, replyTo, resetSession, retry, retryTaken, sync, closeRetryReview,
  };
}
