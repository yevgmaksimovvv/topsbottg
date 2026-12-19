import { $, state } from "./store.js";

let confirmationHandlers;

export function clearConfirmation() {
  const dialog = $("confirm-dialog");
  if (!dialog) return;
  confirmationHandlers?.abort();
  confirmationHandlers = null;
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
  title,
  content,
  warning = "",
  recipients = null,
  confirmDisabled = false,
  hideClose = false,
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
  dialog.querySelectorAll("[data-dialog-cancel]").forEach((button) => {
    button.onclick = () => dialog.close("cancel");
  });
  const handleConfirm = async () => {
    if (state.dialogBusy) return;
    state.dialogBusy = true;
    confirmButton.disabled = true;
    try {
      const reopen = await onConfirm();
      if (dialog.open && confirmButton.onclick === handleConfirm) {
        if (typeof reopen === "function") dialog.addEventListener("close", reopen, { once: true, signal });
        dialog.close("confirm");
      }
    } finally {
      state.dialogBusy = false;
      if (confirmButton.onclick === handleConfirm) confirmButton.disabled = confirmDisabled;
    }
  };
  confirmButton.onclick = handleConfirm;
  dialog.addEventListener(
    "close",
    () => {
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
    { once: true, signal },
  );
  // Native Escape restores the element focused immediately before showModal().
  if (focusOrigin !== document.activeElement) focusOrigin?.focus({ preventScroll: true });
  dialog.showModal();
  dialog.querySelector(".dialog-actions [data-dialog-cancel]").focus();
}
