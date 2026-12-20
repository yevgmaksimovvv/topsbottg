import { showConfirmation, clearConfirmation } from "./confirmation-dialog.js";
import { SEARCH_DEBOUNCE_MS } from "./constants.js";
import { setToast, state } from "./store.js";
import { escapeHtml } from "./utils.js";

const el = (id) => document.getElementById(id);
const html = (value) => escapeHtml(String(value ?? ""));
const statuses = {
  queued: "В очереди",
  sending: "Отправляется",
  sent: "Отправлено",
  failed: "Ошибка доставки",
};
const plural = new Intl.PluralRules("ru");
const formatDate = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short" });
const identityKey = () => window.crypto?.randomUUID?.() ||
  Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
const campaign = {
  client: null,
  onAuthError: null,
  screen: null,
  screenGeneration: 0,
  scope: "",
  userIds: new Set(),
  groupIds: new Set(),
  names: new Map(),
  users: [],
  search: "",
  filterGroup: "",
  offset: 0,
  hasMore: false,
  userState: "",
  userGeneration: 0,
  userController: null,
  searchTimer: null,
  text: "",
  review: null,
  previewController: null,
  sending: false,
  submission: null,
  history: [],
  cursor: null,
  historyRefreshPending: false,
  historyFailure: null,
  historyController: null,
  detail: null,
  selectedCampaignId: null,
  detailController: null,
  detailRefreshPending: false,
  detailFailed: false,
  retryOperation: null,
  eventTimer: null,
};

const message = (id, value) => { el(id).textContent = value || ""; };
const setHidden = (id, hidden) => { el(id).hidden = hidden; };
const failure = (error, target) => {
  if (error?.name === "AbortError") return false;
  if (error?.status === 401 || error?.status === 403) {
    campaign.onAuthError?.(error);
    return false;
  }
  message(target, error?.message || "Сервер временно недоступен. Повторите запрос.");
  return true;
};
const validDigest = (value) => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
const changedMessage = "Состав получателей изменился. Подтвердите обновлённый список.";
const sorted = (ids) => [...ids].sort((a, b) => a - b);
const criteria = () => campaign.scope === "all_registered"
  ? { scope: "all_registered", user_ids: [], study_group_ids: [] }
  : { user_ids: sorted(campaign.userIds), study_group_ids: sorted(campaign.groupIds) };
const addresseeCount = (n) => n + (plural.select(n) === "one" ? " получатель" :
  plural.select(n) === "few" ? " получателя" : " получателей");
const sendCount = (n) => "Отправить " + n + (plural.select(n) === "one" ? " получателю" : " получателям");

function updateSubmit() {
  const button = el("campaign-preview-button");
  const locked = campaign.sending || Boolean(campaign.submission);
  const hasSelection = campaign.scope === "all_registered" ||
    (campaign.scope === "manual" && (campaign.userIds.size > 0 || campaign.groupIds.size > 0));
  button.disabled = campaign.sending || (!campaign.submission &&
    (!hasSelection || !campaign.text.trim()));
  button.textContent = campaign.submission ? "Повторить отправку" : "Разослать";
  for (const field of el("campaign-editor").querySelectorAll('input, select, textarea'))
    field.disabled = locked;
  el("campaign-clear-scope").disabled = locked;
  el("campaign-more-users").disabled = locked || campaign.userState === "loading";
  el("campaign-groups").hidden = !state.studyGroups.length;
  message("campaign-groups-label", "Добавить группы" + (campaign.groupIds.size
    ? " · " + campaign.groupIds.size + " выбрано" : ""));
  setHidden("campaign-clear-scope", campaign.scope !== "all_registered");
  setHidden("campaign-manual", campaign.scope !== "manual");
}

function updateManualSelection() {
  const visible = new Set(campaign.users.map((user) => Number(user.id)));
  const hidden = [...campaign.userIds].filter((id) => !visible.has(id));
  setHidden("campaign-manual-selection", !campaign.userIds.size);
  message("campaign-selection", "Выбрано вручную · " + campaign.userIds.size);
  setHidden("campaign-hidden-selection", !hidden.length);
  el("campaign-hidden-users").innerHTML = hidden.map((id) =>
    "<li>" + html(campaign.names.get(id)) + "</li>").join("");
}

function renderGroups() {
  el("campaign-group-options").innerHTML = state.studyGroups.map((group) =>
    '<label class="campaign-group"><input type="checkbox" data-campaign-group="' + Number(group.id) +
    '"' + (campaign.groupIds.has(Number(group.id)) ? " checked" : "") +
    '><span>' + html(group.code || group.display_code) + "</span></label>").join("");
  const filter = el("campaign-user-filter");
  filter.replaceChildren(new Option("Все группы", ""));
  for (const group of state.studyGroups)
    filter.add(new Option(group.code || group.display_code, String(group.id)));
  filter.value = campaign.filterGroup;
}

function renderUsers() {
  const node = el("campaign-users");
  const focusedId = document.activeElement?.dataset.campaignUser;
  const scroll = node.scrollTop;
  node.innerHTML = campaign.users.map((user) => {
    const id = Number(user.id);
    return '<label class="campaign-user"><input type="checkbox" data-campaign-user="' + id + '"' +
      (campaign.userIds.has(id) ? " checked" : "") +
      '><span><strong>' + html(user.full_name) + "</strong>" +
      '<small>' + html(user.study_group?.code || "Без группы") + "</small></span></label>";
  }).join("");
  if (!campaign.users.length && campaign.userState === "ready")
    node.innerHTML = '<p class="campaign-empty">Пользователи не найдены.</p>';
  if (focusedId) (node.querySelector('[data-campaign-user="' + focusedId + '"]') || node)
    .focus({ preventScroll: true });
  node.scrollTop = scroll;
  setHidden("campaign-more-users", !campaign.hasMore);
  updateManualSelection();
  updateSubmit();
}

function cancelUserSearch() {
  ++campaign.userGeneration;
  campaign.userController?.abort();
  campaign.userController = null;
  clearTimeout(campaign.searchTimer);
}

async function loadUsers(reset = false) {
  if (campaign.screen !== "compose" || campaign.scope !== "manual" ||
      (!reset && campaign.userController)) return;
  cancelUserSearch();
  const token = campaign.userGeneration;
  const controller = new AbortController();
  campaign.userController = controller;
  campaign.userState = "loading";
  setHidden("campaign-user-retry", true);
  message("campaign-user-status", campaign.users.length ? "" : "Загружаем пользователей…");
  updateSubmit();
  try {
    const result = await campaign.client.users({
      search: campaign.search, study_group_id: campaign.filterGroup,
      offset: reset ? 0 : campaign.offset, limit: 50, signal: controller.signal,
    });
    if (token !== campaign.userGeneration) return;
    const users = reset ? new Map() : new Map(campaign.users.map((user) => [Number(user.id), user]));
    for (const user of result.items || []) users.set(Number(user.id), user);
    campaign.users = [...users.values()];
    campaign.offset = Number(result.offset || 0) + (result.items || []).length;
    campaign.hasMore = Boolean(result.has_more);
    campaign.userState = "ready";
    message("campaign-user-status", "");
    renderUsers();
    if (reset) el("campaign-users").scrollTop = 0;
  } catch (error) {
    if (token === campaign.userGeneration && failure(error, "campaign-user-status")) {
      campaign.userState = "error";
      const retry = el("campaign-user-retry");
      retry.dataset.reset = String(reset);
      retry.hidden = false;
    }
  } finally {
    if (campaign.userController === controller) {
      campaign.userController = null;
      updateSubmit();
    }
  }
}

function showScreen(type) {
  campaign.screen = type;
  for (const id of [
    "inbox-list-screen", "inbox-new-screen", "inbox-history-screen",
    "inbox-campaign-compose-screen", "inbox-campaign-history-screen",
  ]) setHidden(id, id !== (type === "compose"
    ? "inbox-campaign-compose-screen" : "inbox-campaign-history-screen"));
  setHidden("inbox-back", false);
  el("inbox-back").setAttribute("aria-label", "Назад к диалогам");
  el("inbox-title").textContent = type === "compose" ? "Создать рассылку" : "История рассылок";
  el("inbox-title").focus();
}

export function backFromCampaignReview() {
  if (campaign.screen !== "compose" || !el("confirm-dialog").open ||
      !el("dialog-content").querySelector(".campaign-confirmation")) return false;
  if (!campaign.sending) el("confirm-dialog").close("cancel");
  return true;
}

export function campaignsActive() {
  return campaign.screen !== null;
}

function clearDetail() {
  campaign.detailController?.abort();
  campaign.detailController = null;
  campaign.detailRefreshPending = false;
  campaign.detail = null;
  campaign.detailFailed = false;
  campaign.selectedCampaignId = null;
  message("campaign-detail-status", "");
  renderDetail();
  el("campaign-history-list").after(el("campaign-detail"));
}

export function leaveCampaignScreens() {
  if (!campaign.screen) return;
  campaign.screenGeneration++;
  campaign.screen = null;
  cancelUserSearch();
  campaign.historyController?.abort();
  campaign.historyController = null;
  campaign.historyRefreshPending = false;
  clearTimeout(campaign.eventTimer);
  campaign.eventTimer = null;
  campaign.previewController?.abort();
  campaign.previewController = null;
  if (el("dialog-content").querySelector(".campaign-confirmation")) clearConfirmation();
  if (!campaign.submission) campaign.review = null;
  setHidden("inbox-campaign-compose-screen", true);
  setHidden("inbox-campaign-history-screen", true);
  clearDetail();
}

function resetDraft() {
  campaign.scope = "";
  campaign.userIds.clear();
  campaign.names.clear();
  campaign.groupIds.clear();
  campaign.text = "";
  campaign.review = null;
  campaign.submission = null;
  el("campaign-text").value = "";
  el("campaign-groups").open = false;
}

export function resetCampaignSession() {
  leaveCampaignScreens();
  resetDraft();
  campaign.client = null;
  campaign.onAuthError = null;
  campaign.sending = false;
  campaign.retryOperation = null;
  campaign.users = [];
  campaign.search = "";
  campaign.filterGroup = "";
  campaign.offset = 0;
  campaign.hasMore = false;
  campaign.userState = "";
  campaign.history = [];
  campaign.cursor = null;
  campaign.historyFailure = null;
  el("campaign-user-search").value = "";
  el("campaign-group-options").replaceChildren();
  el("campaign-users").replaceChildren();
  el("campaign-history-list").replaceChildren();
  message("campaign-compose-error", "");
  message("campaign-user-status", "");
  message("campaign-history-status", "");
  setHidden("campaign-user-retry", true);
  updateManualSelection();
  updateSubmit();
}

function renderCompose() {
  el("campaign-text").value = campaign.text;
  el("campaign-user-search").value = campaign.search;
  for (const radio of el("campaign-editor").querySelectorAll('[name="campaign-scope"]'))
    radio.checked = radio.value === campaign.scope;
  renderGroups();
  renderUsers();
}

export function openCampaignCompose(client, onAuthError) {
  if (!client || typeof client.campaignPreview !== "function") return;
  leaveCampaignScreens();
  campaign.client = client;
  campaign.onAuthError = onAuthError;
  showScreen("compose");
  renderCompose();
  // Keep the draft and the loaded manual page between screens; the preview resolves fresh IDs.
  if (campaign.scope === "manual" && campaign.userState !== "ready") void loadUsers(true);
}

export function openCampaignHistory(client, onAuthError, created = null) {
  if (!client || typeof client.campaignList !== "function") return;
  leaveCampaignScreens();
  campaign.client = client;
  campaign.onAuthError = onAuthError;
  showScreen("history");
  if (created && !campaign.history.some((item) => item.id === created.id))
    campaign.history.unshift(created);
  const scroll = el("inbox-campaign-history-screen").querySelector(".campaign-content");
  scroll.scrollTop = 0;
  renderHistory();
  void loadHistory(true);
}

function changeScope(scope) {
  const previous = campaign.scope;
  campaign.scope = scope;
  message("campaign-compose-error", "");
  updateSubmit();
  if (scope === "manual" && campaign.userState !== "ready") void loadUsers(true);
  if (previous === "manual" && scope !== "manual") cancelUserSearch();
}

function recipientChanges(previous, current) {
  const changes = document.createElement("p");
  changes.className = "campaign-confirmation-note";
  const oldIds = new Set(previous.recipients.map((row) => row.user_id));
  const newIds = new Set(current.recipients.map((row) => row.user_id));
  const removed = previous.recipients.filter((row) => !newIds.has(row.user_id));
  const added = current.recipients.filter((row) => !oldIds.has(row.user_id));
  const label = (name, rows) => rows.length
    ? name + (rows.length === 1 ? " · " + rows[0].full_name : " · " + rows.length) : "";
  changes.textContent = [changedMessage, label("Добавлены", added), label("Исключены", removed)]
    .filter(Boolean).join(" ");
  return changes;
}

function renderReview(body, review, previous = null) {
  const count = document.createElement("p");
  count.id = "campaign-preview-count";
  count.setAttribute("role", "status");
  const text = document.createElement("p");
  text.id = "campaign-preview-text";
  text.className = "campaign-preview-message";
  text.textContent = review.text;
  const audience = review.audience;
  count.textContent = audience
    ? (review.criteria.scope ? "Всем зарегистрированным · " : "") + addresseeCount(audience.recipient_count)
    : "Уточняем состав получателей…";
  body.replaceChildren(count, text);
  if (!audience) return;
  if (previous) body.prepend(recipientChanges(previous, audience));
  if (audience.recipient_count === 1) {
    const person = document.createElement("p");
    person.textContent = audience.recipients[0].full_name +
      " · " + (audience.recipients[0].study_group_name || "Без группы");
    count.after(person);
  } else if (audience.recipient_count > 1) {
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = "Состав рассылки";
    const list = document.createElement("div");
    list.id = "campaign-preview-users";
    list.className = "campaign-preview-users";
    list.tabIndex = 0;
    details.append(summary, list);
    // Construct the optional list only if the administrator opens it.
    details.addEventListener("toggle", () => {
      if (!details.open || list.hasChildNodes()) return;
      list.innerHTML = audience.recipients.map((user) =>
        '<div class="campaign-preview-user"><span>' + html(user.full_name) +
        '</span><small>' + html(user.study_group_name || "Без группы") + "</small></div>").join("");
    });
    body.append(details);
  } else {
    count.textContent = "По выбранным критериям нет зарегистрированных получателей.";
  }
  const button = el("dialog-confirm");
  button.disabled = !audience.recipient_count;
  button.textContent = campaign.submission ? "Повторить отправку" : sendCount(audience.recipient_count);
}

async function previewCampaign(previous = null) {
  if (campaign.screen !== "compose" || campaign.sending || el("confirm-dialog").open ||
      el("campaign-preview-button").disabled) return;
  const review = campaign.submission ? campaign.review : { text: campaign.text, criteria: criteria() };
  const body = document.createElement("div");
  body.className = "campaign-confirmation";
  campaign.review = review;
  const generation = campaign.screenGeneration;
  const isCurrent = () => campaign.screen === "compose" && campaign.screenGeneration === generation &&
    body.isConnected && el("confirm-dialog").open;
  showConfirmation({
    title: "Отправить рассылку?",
    content: body,
    confirmLabel: "Отправить",
    confirmDisabled: true,
    pendingMessage: "Ставим рассылку в очередь…",
    focusOrigin: el("campaign-preview-button"),
    focusFallback: "#inbox-title",
    onConfirm: () => confirmCampaign(review, generation),
  });
  const controller = new AbortController();
  renderReview(body, review);
  if (campaign.submission) return;
  el("confirm-dialog").addEventListener("close", () => {
    if (!isCurrent()) controller.abort();
  }, { signal: controller.signal });
  campaign.previewController?.abort();
  campaign.previewController = controller;
  message("campaign-compose-error", "");
  try {
    const result = await campaign.client.campaignPreview(review.criteria, { signal: controller.signal });
    if (!isCurrent() || controller.signal.aborted) return;
    if (!validDigest(result.recipient_set_sha256))
      throw new Error("Сервер не подтвердил состав получателей. Повторите запрос.");
    review.audience = result;
    renderReview(body, review, previous);
  } catch (error) {
    if (!isCurrent() || controller.signal.aborted) return;
    if (failure(error, "campaign-compose-error")) el("confirm-dialog").close("error");
  } finally {
    if (campaign.previewController === controller) campaign.previewController = null;
    controller.abort();
  }
}

async function confirmCampaign(review, generation) {
  if (campaign.sending || !review.audience?.recipient_count) return;
  const submission = campaign.submission || Object.freeze({
    ...review.criteria, text: review.text, idempotency_key: identityKey(),
    recipient_set_sha256: review.audience.recipient_set_sha256,
  });
  campaign.submission = submission;
  const sameScreen = () => campaign.screen === "compose" && campaign.screenGeneration === generation;
  campaign.sending = true;
  message("campaign-compose-error", "");
  updateSubmit();
  try {
    const created = await campaign.client.campaignCreate(submission);
    if (campaign.submission !== submission) return;
    resetDraft();
    if (!sameScreen()) {
      if (campaign.screen === "compose") renderCompose();
      setToast("Рассылка поставлена в очередь.", "success");
      return;
    }
    openCampaignHistory(campaign.client, campaign.onAuthError, created);
    setToast("Рассылка поставлена в очередь.", "success");
  } catch (error) {
    if (campaign.submission !== submission) return;
    if (error?.status === 401 || error?.status === 403) {
      failure(error, "campaign-compose-error");
    } else if (error?.status === 409 && error.conflictType === "campaign_recipient_set_changed") {
      campaign.submission = null;
      campaign.review = null;
      if (sameScreen()) return () => {
        if (sameScreen()) void previewCampaign(review.audience);
      };
      setToast(changedMessage, "warning");
    } else {
      if (error?.status === 409 || error?.status === 422) {
        campaign.submission = null;
        campaign.review = null;
      }
      if (sameScreen()) failure(error, "campaign-compose-error");
      else setToast(error?.message || "Не удалось подтвердить отправку рассылки.", "warning");
    }
  } finally {
    if (!campaign.submission || campaign.submission === submission) campaign.sending = false;
    updateSubmit();
  }
}

function campaignOutcome(item) {
  const active = item.queued_count + item.sending_count;
  return [
    item.sent_count ? "Отправлено " + item.sent_count + " из " + item.recipient_count : "",
    active ? "В работе · " + active : "",
    item.failed_count ? "Ошибок · " + item.failed_count : "",
    item.delivery_outcome_uncertain_count
      ? "Неизвестный исход · " + item.delivery_outcome_uncertain_count : "",
  ].filter(Boolean).join("  •  ");
}

function renderHistory() {
  const list = el("campaign-history-list");
  const saved = new Map([...list.querySelectorAll(".campaign-history-row")]
    .map((row) => [Number(row.dataset.historyId), row]));
  const detail = el("campaign-detail");
  let next = list.firstElementChild;
  for (const item of campaign.history) {
    let row = saved.get(item.id);
    if (!row) {
      row = document.createElement("article");
      row.className = "campaign-history-row";
      row.dataset.historyId = item.id;
      row.innerHTML = '<button type="button" class="campaign-history-item" aria-expanded="false">' +
        '<span class="campaign-history-title"><time></time></span>' +
        '<span class="campaign-history-text"></span><small class="campaign-history-state"></small></button>';
      row.firstElementChild.dataset.campaignId = item.id;
    }
    const button = row.firstElementChild;
    const time = button.querySelector("time");
    if (time.dateTime !== item.created_at) {
      time.dateTime = item.created_at;
      time.textContent = formatDate.format(new Date(item.created_at));
    }
    const text = button.querySelector(".campaign-history-text");
    const title = item.text || "Рассылка #" + item.id;
    if (text.textContent !== title) text.textContent = title;
    const outcome = button.querySelector(".campaign-history-state");
    const renderedOutcome = campaignOutcome(item);
    if (outcome.textContent !== renderedOutcome) outcome.textContent = renderedOutcome;
    const selected = campaign.selectedCampaignId === item.id;
    button.setAttribute("aria-expanded", String(selected));
    if (selected) {
      button.setAttribute("aria-controls", detail.id);
      if (detail.parentElement !== row) row.append(detail);
    } else button.removeAttribute("aria-controls");
    if (row !== next) list.insertBefore(row, next);
    next = row.nextElementSibling;
    saved.delete(item.id);
  }
  for (const row of saved.values()) {
    if (row.contains(detail)) list.after(detail);
    row.remove();
  }
  list.querySelector(".campaign-empty")?.remove();
  if (!campaign.history.length && !campaign.historyController && campaign.historyFailure === null)
    list.insertAdjacentHTML("beforeend", '<p class="campaign-empty">Рассылок пока нет.</p>');
  setHidden("campaign-history-more", !campaign.cursor);
  el("campaign-history-more").disabled = Boolean(campaign.historyController);
  setHidden("campaign-history-refresh", campaign.historyFailure === null);
}

async function loadHistory(refresh = false) {
  if (campaign.screen !== "history") return;
  if (campaign.historyController) {
    if (refresh) campaign.historyRefreshPending = true;
    return;
  }
  const controller = new AbortController();
  const client = campaign.client;
  campaign.historyController = controller;
  if (!campaign.history.length) message("campaign-history-status", "Загружаем рассылки…");
  renderHistory();
  let cursor = refresh ? null : campaign.cursor;
  const items = refresh ? [] : [...campaign.history];
  const oldest = refresh ? campaign.history.at(-1)?.id : null;
  const limit = refresh ? Math.max(50, Math.min(100, campaign.history.length)) : 50;
  try {
    do {
      const result = await client.campaignList({ cursor, limit, signal: controller.signal });
      if (campaign.historyController !== controller) return;
      items.push(...result.items);
      cursor = result.next_cursor ?? null;
      // Preserve the deepest loaded campaign even if new campaigns shifted the pages.
    } while (oldest != null && cursor && items.at(-1).id > oldest);
    campaign.history = items;
    campaign.cursor = cursor;
    campaign.historyFailure = null;
    message("campaign-history-status", "");
  } catch (error) {
    if (campaign.historyController === controller && failure(error, "campaign-history-status"))
      campaign.historyFailure = refresh;
  } finally {
    if (campaign.historyController === controller) {
      campaign.historyController = null;
      renderHistory();
      if (campaign.historyRefreshPending) {
        campaign.historyRefreshPending = false;
        void loadHistory(true);
      }
    }
  }
}

function renderDetail() {
  const detail = campaign.detail;
  const selected = campaign.selectedCampaignId;
  setHidden("campaign-detail", selected == null);
  const retryButton = el("campaign-retry-button");
  const canRetry = Boolean(detail?.recipients.some((recipient) => recipient.status === "failed"));
  const warnOnRetry = canRetry && detail.recipients.some(
    (recipient) => recipient.status === "failed" && recipient.delivery_outcome_uncertain,
  );
  retryButton.hidden = !canRetry;
  retryButton.disabled = campaign.retryOperation != null || campaign.detailFailed ||
    !validDigest(detail?.retry_failed_sha256);
  setHidden("campaign-retry-warning", !warnOnRetry);
  setHidden("campaign-detail-refresh", !campaign.detailFailed);
  if (warnOnRetry) retryButton.setAttribute("aria-describedby", "campaign-retry-warning");
  else retryButton.removeAttribute("aria-describedby");
  message("campaign-detail-id", selected == null ? "" : "#" + selected);
  const row = campaign.history.find((item) => item.id === selected);
  const text = el("campaign-detail-text");
  const content = detail?.text || row?.text || "";
  if (text.textContent !== content) text.textContent = content;
  const recipients = el("campaign-detail-recipients");
  const scroll = recipients.scrollTop;
  recipients.innerHTML = (detail?.recipients || []).map((recipient) =>
    '<div class="campaign-recipient"><span><strong>' + html(recipient.full_name) +
    '</strong><small>' + html(recipient.study_group_name || "Без группы") +
    '</small></span><span>' + html(statuses[recipient.status] || recipient.status) +
    (recipient.error_code ? '<small class="campaign-error">' + html(recipient.error_code) + "</small>" : "") +
    (recipient.delivery_outcome_uncertain
      ? '<small class="campaign-delivery-warning">' + (recipient.status === "sent"
        ? "Возможен дубль" : "Исход попытки неизвестен") + "</small>" : "") +
    (recipient.retry_count ? '<small>Повторов: ' + Number(recipient.retry_count) + "</small>" : "") +
    "</span></div>").join("");
  recipients.scrollTop = scroll;
}

async function loadDetail(id, refresh = false) {
  if (id == null || campaign.screen !== "history" || campaign.selectedCampaignId !== id) return;
  if (campaign.detailController) {
    if (refresh) campaign.detailRefreshPending = true;
    return;
  }
  const controller = new AbortController();
  campaign.detailController = controller;
  if (!campaign.detail) message("campaign-detail-status", "Загружаем получателей…");
  try {
    const detail = await campaign.client.campaignDetail(id, { signal: controller.signal });
    if (campaign.detailController !== controller) return;
    campaign.detail = detail;
    campaign.detailFailed = false;
    message("campaign-detail-status", "");
    renderDetail();
  } catch (error) {
    if (campaign.detailController === controller && failure(error, "campaign-detail-status")) {
      campaign.detailFailed = true;
      renderDetail();
    }
  } finally {
    if (campaign.detailController === controller) {
      campaign.detailController = null;
      if (campaign.detailRefreshPending) {
        campaign.detailRefreshPending = false;
        void loadDetail(id, true);
      }
    }
  }
}

function toggleDetail(id) {
  const open = campaign.selectedCampaignId !== id;
  clearDetail();
  if (open) campaign.selectedCampaignId = id;
  renderHistory();
  if (open) {
    renderDetail();
    void loadDetail(id);
  }
}

async function retryFailed() {
  const digest = campaign.detail?.retry_failed_sha256;
  if (!validDigest(digest) || !campaign.detail.recipients.some((row) => row.status === "failed") ||
      campaign.detailFailed || campaign.retryOperation) return;
  const id = campaign.selectedCampaignId;
  const client = campaign.client;
  const operation = {};
  campaign.retryOperation = operation;
  renderDetail();
  message("campaign-detail-status", "Ставим в очередь неуспешные доставки…");
  try {
    const summary = await client.campaignRetry(id, digest);
    if (campaign.retryOperation !== operation || campaign.screen !== "history") return;
    const index = campaign.history.findIndex((item) => item.id === id);
    if (index >= 0) campaign.history[index] = summary;
    renderHistory();
    if (campaign.selectedCampaignId === id) {
      campaign.detailController?.abort();
      campaign.detailController = null;
      campaign.detailRefreshPending = false;
      await loadDetail(id);
    }
    void loadHistory(true);
  } catch (error) {
    if (campaign.retryOperation !== operation) return;
    if (error?.status === 401 || error?.status === 403) failure(error, "campaign-detail-status");
    else if (campaign.screen === "history" && campaign.selectedCampaignId === id) {
      if (error?.status === 409) {
        campaign.detailController?.abort();
        campaign.detailController = null;
        campaign.detailRefreshPending = false;
        await loadDetail(id);
        if (campaign.retryOperation === operation && campaign.selectedCampaignId === id &&
            !campaign.detailFailed) message("campaign-detail-status",
          "Состав неуспешных доставок изменился. Проверьте обновлённый список перед повтором.");
        return;
      }
      failure(error, "campaign-detail-status");
      campaign.detailFailed = true;
      renderDetail();
    }
  } finally {
    if (campaign.retryOperation === operation) {
      campaign.retryOperation = null;
      if (campaign.screen === "history") renderDetail();
    }
  }
}

export function refreshCampaignsFromEvent() {
  if (campaign.screen !== "history") return;
  if (campaign.eventTimer != null) return;
  campaign.eventTimer = window.setTimeout(() => {
    campaign.eventTimer = null;
    if (campaign.screen !== "history") return;
    void loadHistory(true);
    void loadDetail(campaign.selectedCampaignId, true);
  }, 350);
}

export function bindCampaignControls() {
  for (const radio of el("campaign-editor").querySelectorAll('[name="campaign-scope"]')) {
    radio.addEventListener("change", (event) => changeScope(event.target.value));
  }
  el("campaign-clear-scope").addEventListener("click", () => {
    const radio = el("campaign-editor").querySelector('[value="all_registered"]');
    radio.checked = false;
    radio.focus({ preventScroll: true });
    changeScope("");
  });
  el("campaign-group-options").addEventListener("change", (event) => {
    const id = Number(event.target.dataset.campaignGroup);
    if (!id) return;
    if (event.target.checked) campaign.groupIds.add(id);
    else campaign.groupIds.delete(id);
    message("campaign-compose-error", "");
    updateSubmit();
  });
  el("campaign-users").addEventListener("change", (event) => {
    const id = Number(event.target.dataset.campaignUser);
    if (!id) return;
    if (event.target.checked) {
      campaign.userIds.add(id);
      campaign.names.set(id, campaign.users.find((user) => Number(user.id) === id)?.full_name);
    } else {
      campaign.userIds.delete(id);
      campaign.names.delete(id);
    }
    message("campaign-compose-error", "");
    updateManualSelection();
    updateSubmit();
  });
  el("campaign-user-search").addEventListener("input", (event) => {
    campaign.search = event.target.value;
    cancelUserSearch();
    campaign.userState = "loading";
    updateSubmit();
    campaign.searchTimer = window.setTimeout(() => void loadUsers(true), SEARCH_DEBOUNCE_MS);
  });
  el("campaign-user-filter").addEventListener("change", (event) => {
    campaign.filterGroup = event.target.value;
    void loadUsers(true);
  });
  el("campaign-more-users").addEventListener("click", () => void loadUsers());
  el("campaign-user-retry").addEventListener("click", (event) =>
    void loadUsers(event.currentTarget.dataset.reset === "true"));
  el("campaign-text").addEventListener("input", (event) => {
    campaign.text = event.target.value;
    message("campaign-compose-error", "");
    updateSubmit();
  });
  el("campaign-preview-button").addEventListener("click", () => void previewCampaign());
  el("campaign-history-refresh").addEventListener("click", () =>
    void loadHistory(campaign.historyFailure === true));
  el("campaign-history-new").addEventListener("click", () =>
    openCampaignCompose(campaign.client, campaign.onAuthError));
  el("campaign-history-more").addEventListener("click", () => void loadHistory());
  el("campaign-history-list").addEventListener("click", (event) => {
    const row = event.target.closest("[data-campaign-id]");
    if (row) toggleDetail(Number(row.dataset.campaignId));
  });
  el("campaign-detail-refresh").addEventListener("click", () => void loadDetail(campaign.selectedCampaignId));
  el("campaign-retry-button").addEventListener("click", () => void retryFailed());
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") refreshCampaignsFromEvent();
  });
  window.addEventListener("focus", refreshCampaignsFromEvent);
}
