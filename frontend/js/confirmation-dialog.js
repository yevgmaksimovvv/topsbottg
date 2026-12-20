import { $, state } from "./store.js";

let confirmationHandlers;

function setPending(dialog, message) {
  const pending = Boolean(message);
  dialog.toggleAttribute("data-pending", pending);
  if (pending) dialog.setAttribute("closedby", "none");
  else dialog.removeAttribute("closedby");
  const progress = $("dialog-progress");
  progress.textContent = message;
  progress.hidden = !pending;
  if (pending) progress.focus();
  for (const button of dialog.querySelectorAll("[data-dialog-cancel]")) button.disabled = pending;
}

export function clearConfirmation() {
  const dialog = $("confirm-dialog");
  if (!dialog) return;
  confirmationHandlers?.abort();
  confirmationHandlers = null;
  setPending(dialog, "");
  const confirmButton = $("dialog-confirm");
  confirmButton.onclick = null;
  confirmButton.disabled = true;
  confirmButton.textContent = "";
  dialog.querySelectorAll("[data-dialog-cancel]").forEach((button) => {
    button.onclick = null;
  });
  for (const id of ["dialog-title", "dialog-content", "dialog-recipients", "dialog-warning"])
    $(id).replaceChildren();
  if (dialog.open) dialog.close("cancel");
}

export function showConfirmation({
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
  const dialog = $("confirm-dialog");
  if (dialog.open) return;
  confirmationHandlers?.abort();
  confirmationHandlers = new AbortController();
  const { signal } = confirmationHandlers;
  dialog.querySelector("#dialog-title").textContent = title;
  const contentNode = dialog.querySelector("#dialog-content");
  if (typeof content === "string") contentNode.textContent = content;
  else contentNode.replaceChildren(content);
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
  setPending(dialog, "");
  dialog.addEventListener("cancel", (event) => {
    if (dialog.hasAttribute("data-pending")) event.preventDefault();
  }, { signal });
  dialog.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && event.currentTarget.hasAttribute("data-pending")) {
      event.preventDefault();
      event.stopPropagation();
    }
    if (event.key === "Enter" && event.repeat) event.preventDefault();
  }, { signal });
  const handleConfirm = async () => {
    if (state.dialogBusy) return;
    state.dialogBusy = true;
    confirmButton.disabled = true;
    if (pendingMessage) setPending(dialog, pendingMessage);
    try {
      const reopen = await onConfirm();
      if (dialog.open && confirmButton.onclick === handleConfirm) {
        if (typeof reopen === "function") dialog.addEventListener("close", reopen, { once: true, signal });
        dialog.close("confirm");
      }
    } finally {
      state.dialogBusy = false;
      if (confirmButton.onclick === handleConfirm) {
        confirmButton.disabled = confirmDisabled;
        if (pendingMessage) setPending(dialog, "");
      }
    }
  };
  confirmButton.onclick = handleConfirm;
  const restoreFocus = () => {
    // A close event from a previous confirmation may arrive after reopening.
    if (dialog.open || confirmButton.onclick !== handleConfirm) return;
    dialog.removeEventListener("close", restoreFocus);
    const active = document.activeElement;
    // The browser restores focus before dispatching close. A later Tab takes precedence.
    if (active && active !== document.body && active !== document.documentElement && !dialog.contains(active)) return;
    if (focusOrigin?.isConnected && !focusOrigin.closest(".hidden, [hidden]"))
      focusOrigin.focus();
    else if (focusFallback && document.querySelector(focusFallback))
      document.querySelector(focusFallback).focus();
    else
      document.querySelector(`[data-mobile-view="${state.activeMobileView}"]`)?.focus();
  };
  dialog.addEventListener("close", restoreFocus, { signal });
  // Native Escape restores the element focused immediately before showModal().
  if (focusOrigin !== document.activeElement) focusOrigin?.focus({ preventScroll: true });
  dialog.showModal();
  const cancelButton = dialog.querySelector(".dialog-actions [data-dialog-cancel]");
  cancelButton.textContent = cancelLabel;
  cancelButton.focus();
}
