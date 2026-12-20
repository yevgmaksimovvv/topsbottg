"use strict";

const statusNode = document.getElementById("download-status");
const nameNode = document.getElementById("download-name");
const saveButton = document.getElementById("download-save");
const controller = new AbortController();
const reopen = "Откройте документ снова из переписки TOPSBOT.";
let fileUrl = "";

function downloadFilename(disposition) {
  const match = /(?:^|;)\s*filename\*\s*=\s*UTF-8''([^;]+)/i.exec(disposition || "");
  if (!match) return "document.bin";
  try {
    const name = decodeURIComponent(match[1].trim())
      .replaceAll("\\", "/").split("/").at(-1)
      .replace(/[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069<>:"|?*]/g, "_")
      .trim().replace(/\.+$/, "");
    if (!name || name.startsWith(".")) return "document.bin";
    return /\.(?:pdf|txt|zip|xlsx|docx|pptx|jpe?g|png)$/i.test(name)
      ? name : name + ".bin";
  } catch {
    return "document.bin";
  }
}

function saveFile() {
  if (!fileUrl) return;
  const link = document.createElement("a");
  link.href = fileUrl;
  link.download = nameNode.textContent;
  document.body.append(link);
  link.click();
  link.remove();
}

saveButton.addEventListener("click", saveFile);
window.addEventListener("pagehide", () => {
  controller.abort();
  if (fileUrl) URL.revokeObjectURL(fileUrl);
  fileUrl = "";
  nameNode.textContent = "";
  nameNode.hidden = saveButton.hidden = true;
  statusNode.textContent = reopen;
}, { once: true });

async function receiveDocument() {
  let ticket = location.hash.slice(1);
  let timeout;
  try {
    const cleanUrl = new URL(location.href);
    cleanUrl.hash = "";
    history.replaceState(null, "", cleanUrl.href);
    if (window.top !== window.self || ticket.length !== 43 || !/^[A-Za-z0-9_-]+$/.test(ticket)) {
      statusNode.textContent = "Ссылка недействительна. " + reopen;
      return;
    }
    timeout = window.setTimeout(() => {
      controller.abort();
      statusNode.textContent = "Не удалось получить документ вовремя. " + reopen;
    }, 60_000);
    const request = fetch("/api/admin/document-download", {
      method: "POST",
      headers: { "X-Download-Ticket": ticket },
      credentials: "omit",
      redirect: "error",
      cache: "no-store",
      referrerPolicy: "no-referrer",
      signal: controller.signal,
    });
    ticket = "";
    const response = await request;
    if (response.status === 413) {
      statusNode.textContent = "Документ превышает допустимый размер.";
      return;
    }
    if (response.status === 403) {
      statusNode.textContent = "Срок ссылки истёк или она уже использована. " + reopen;
      return;
    }
    if (response.status !== 200 || response.headers.get("Content-Type")?.split(";")[0].trim() !==
        "application/octet-stream") throw new Error();
    const blob = await response.blob();
    if (controller.signal.aborted) return;
    fileUrl = URL.createObjectURL(blob);
    nameNode.textContent = downloadFilename(response.headers.get("Content-Disposition"));
    nameNode.hidden = saveButton.hidden = false;
    statusNode.textContent = "Если скачивание не началось, нажмите «Сохранить файл».";
    saveFile();
  } catch {
    if (!controller.signal.aborted) statusNode.textContent = "Не удалось получить документ. " + reopen;
  } finally {
    clearTimeout(timeout);
  }
}

void receiveDocument();
