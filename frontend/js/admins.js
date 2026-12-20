import { api, isUnconfirmedWrite } from "./api.js";
import { renderNotifications } from "./render-common.js";
import { SEARCH_DEBOUNCE_MS } from "./constants.js";
import { $, canUseApi, setToast, state } from "./store.js";
import { telegramWebApp } from "./telegram.js";
import { escapeHtml } from "./utils.js";

const dialog = () => $("admins-dialog");
let dialogGeneration = 0;
let directoryRequestId = 0;
let directoryRefreshQueued = false;
let expiryTimer = null;
let searchRequestId = 0;
let searchTimer = null;
let opener = null;
let telegramBack = null;
let busy = false;
let members = [];
let invitations = [];
let candidate = null;
let candidates = [];
let hasMoreCandidates = false;
let pendingInvite = false;
let pendingRevoke = null;
let directoryState = "initial";
let hasDirectorySnapshot = false;
let loadingSearch = false;
let directoryError = "";
let operationError = "";
let searchError = "";

const nameFor = (user) => user?.full_name || (user?.telegram_id ? `ID ${user.telegram_id}` : "Имя не указано");

function canChangeRights() {
  return dialog()?.open && canUseApi() && state.adminRole === "owner" &&
    directoryState === "current" && !busy;
}

function renderMembers() {
  const status = $("admins-status");
  const list = $("admins-members");
  if (!list || !status) return;
  const loading = directoryState === "loading";
  const progress = directoryState === "stale"
    ? "Список прав и приглашений устарел." : directoryError;
  $("admins-refresh").hidden = !progress || busy;
  status.dataset.state = busy ? "loading" : directoryState;
  status.textContent = busy ? "Сохраняем изменение прав…"
    : [operationError, progress].filter(Boolean).join(" ");
  list.setAttribute("aria-busy", String(loading));
  $("admins-refresh").disabled = busy;
  const disabled = canChangeRights() ? "" : "disabled";
  if (loading && !hasDirectorySnapshot) {
    list.innerHTML = '<div class="admins-member-placeholder" aria-hidden="true"></div>'.repeat(3);
    return;
  }
  if (!members.length) {
    list.innerHTML = hasDirectorySnapshot
      ? '<p class="admins-empty">Администраторы не найдены.</p>' : "";
    return;
  }
  list.innerHTML = members.map((member) => {
    const id = Number(member.telegram_id);
    const role = member.role === "owner" ? "Владелец" : "Администратор";
    const confirm = pendingRevoke === id;
    return `<article class="admins-member">
      <div class="admins-member-identity">
        <strong>${escapeHtml(nameFor(member))}</strong>
        <span>${role}</span>
      </div>
      ${member.role === "admin"
        ? `<div class="admins-member-actions">
          ${confirm
            ? `<span class="admins-revoke-warning">Отозвать доступ?</span>
               <button type="button" class="admins-text-button admins-danger"
                 data-admin-action="confirm-revoke" data-admin-id="${id}" ${disabled}>Да, отозвать</button>
               <button type="button" class="admins-text-button"
                 data-admin-action="cancel-revoke">Отмена</button>`
            : `<button type="button" class="admins-text-button admins-danger"
                 data-admin-action="revoke" data-admin-id="${id}" ${disabled}>Отозвать</button>`
          }
        </div>`
        : ""}
    </article>`;
  }).join("");
}

function renderInvitations() {
  const list = $("admins-pending");
  if (!list) return;
  const disabled = canChangeRights() ? "" : "disabled";
  const pending = invitations;
  list.closest("section").hidden = !pending.length;
  list.innerHTML = pending.length
    ? pending.map((item) => `<article class="admins-member">
        <div class="admins-member-identity">
          <strong>${escapeHtml(nameFor(item))}</strong>
          <span>${item.delivery_state === "delivered" || item.delivered_at
            ? "Ожидает ответа"
            : item.delivery_state === "unknown" ? "Результат отправки неизвестен"
            : item.delivery_state === "sending" ? "Отправляется"
            : "В очереди на отправку"}</span>
        </div>
        <button type="button" class="admins-text-button"
          data-admin-action="cancel-invite" data-invite-id="${Number(item.id)}"
          ${disabled}>Отменить</button>
      </article>`).join("")
    : "";
}

function renderCandidate() {
  const target = $("admins-candidate");
  const status = $("admins-search-error");
  if (!target || !status) return;
  status.textContent = searchError || (loadingSearch ? "Ищем пользователя…" : "");
  const disabled = canChangeRights() ? "" : "disabled";
  target.innerHTML = candidates.map((user) => {
    const id = Number(user.telegram_id);
    const selected = Number(candidate?.telegram_id) === id;
    const role = hasDirectorySnapshot
      ? members.find((member) => Number(member.telegram_id) === id)?.role
      : user.role;
    const alreadyInvited = invitations.some((item) =>
      item.status === "pending" && Number(item.target_telegram_id) === id);
    const group = user.study_group || "Группа не указана";
    return `<article class="admins-candidate-card">
      <div class="admins-member-identity">
        <strong>${escapeHtml(nameFor(user))}</strong>
        <span>${escapeHtml(group)} · ID ${id}</span>
      </div>
      ${role
        ? `<p class="admins-empty">${role === "owner" ? "Уже владелец" : "Уже администратор"}</p>`
        : alreadyInvited
          ? '<p class="admins-empty">Приглашение уже отправлено</p>'
          : selected && pendingInvite
            ? `<p class="admins-revoke-warning">Отправить приглашение этому пользователю?</p>
               <div class="admins-candidate-actions">
                 <button type="button" class="button button-primary"
                   data-admin-action="confirm-invite" ${disabled}>Отправить</button>
                 <button type="button" class="button button-quiet"
                   data-admin-action="cancel-invite-confirm" ${disabled}>Отмена</button>
               </div>`
            : `<button type="button" class="button button-primary"
                 data-admin-action="invite" data-admin-id="${id}" ${disabled}>Пригласить</button>`}
    </article>`;
  }).join("") + (hasMoreCandidates
    ? `<button type="button" class="button button-quiet admins-load-more"
         data-admin-action="more-candidates" ${loadingSearch || busy ? "disabled" : ""}>Показать ещё</button>`
    : "");
}

function renderDirectory() {
  renderMembers();
  renderInvitations();
  renderCandidate();
}

function isCurrentDialog(generation) {
  return generation === dialogGeneration && dialog()?.open && state.adminRole === "owner";
}

export function disableAdminControls() {
  state.adminRole = null;
  $("admins-open")?.classList.add("hidden");
  closeAdminDialog();
  resetDialog({ clearSnapshot: true });
  $("admins-search-input").value = "";
  $("admins-search-group").replaceChildren(new Option("Все группы", ""));
}

function handleAccessError(error, initData) {
  if (state.initData !== initData || state.adminRole !== "owner" ||
      (error.status !== 401 && error.status !== 403)) return false;
  disableAdminControls();
  setToast(error.status === 401
    ? "Откройте Mini App заново через Telegram."
    : "Управление правами недоступно. Проверьте свои права и откройте Mini App заново.", "warning");
  renderNotifications();
  return true;
}

export function renderAdminGroups() {
  const select = $("admins-search-group");
  if (!select || state.adminRole !== "owner") return;
  const previous = select.value;
  select.replaceChildren(new Option("Все группы", ""),
    ...state.studyGroups.map((group) => new Option(group.code, String(group.id))));
  if (Array.from(select.options).some((option) => option.value === previous)) select.value = previous;
  else if (previous && dialog()?.open) scheduleCandidateSearch(true);
}

async function activeInvitations(read) {
  const rows = [];
  let cursor = null;
  do {
    const page = await read("/admin/admin-invitations?pending_only=true" +
      (cursor ? "&before_id=" + cursor : ""));
    if (!Array.isArray(page)) throw new Error();
    const last = Number(page.at(-1)?.id);
    if (cursor && last >= cursor) throw new Error();
    rows.push(...page.filter((row) => row.status === "pending"));
    cursor = page.length === 100 ? last : null;
  } while (cursor);
  return rows;
}

export function markDirectoryStale() {
  if (state.adminRole !== "owner") return;
  ++directoryRequestId;
  clearTimeout(expiryTimer);
  directoryState = "stale";
  renderDirectory();
}

// Changes may arrive while a write is committing or an older snapshot is in flight.
export function invalidateDirectory() {
  if (state.adminRole !== "owner" || !canUseApi()) return;
  ++directoryRequestId;
  directoryState = "loading";
  if (dialog()?.open) renderDirectory();
  if (directoryRefreshQueued) return;
  directoryRefreshQueued = true;
  queueMicrotask(() => {
    directoryRefreshQueued = false;
    if (!busy) void refreshDirectory();
  });
}

async function refreshDirectory() {
  if (state.adminRole !== "owner" || !canUseApi() || busy) return;
  clearTimeout(expiryTimer);
  const initData = state.initData;
  const requestId = ++directoryRequestId;
  const isCurrent = () => state.initData === initData && state.adminRole === "owner" &&
    requestId === directoryRequestId;
  const read = async (path) => {
    if (!isCurrent()) throw new Error();
    try {
      return await api(path);
    } catch (error) {
      // A late access denial must still clear the screen if its sibling read failed first.
      handleAccessError(error, initData);
      throw error;
    }
  };
  directoryState = "loading";
  directoryError = "";
  pendingRevoke = null;
  pendingInvite = false;
  candidate = null;
  renderDirectory();
  try {
    const [directory, pending] = await Promise.all([
      read("/admin/admin-directory"),
      activeInvitations(read),
    ]);
    if (!isCurrent()) return;
    if (!Array.isArray(directory) || !Array.isArray(pending)) throw new Error();
    members = directory;
    invitations = pending;
    const nextExpiry = pending.reduce((next, row) => {
      const remaining = Date.parse(row.expires_at) - Date.now();
      return remaining > 0 ? Math.min(next, remaining) : next;
    }, Infinity);
    if (Number.isFinite(nextExpiry)) expiryTimer = setTimeout(invalidateDirectory, nextExpiry + 100);
    hasDirectorySnapshot = true;
    directoryState = "current";
    operationError = "";
  } catch {
    if (!isCurrent()) return;
    directoryState = hasDirectorySnapshot ? "stale" : "initial";
    directoryError = "Не удалось загрузить список прав и приглашений.";
  } finally {
    if (isCurrent()) renderDirectory();
  }
}

function releaseTelegramBackButton() {
  const backButton = telegramBack;
  telegramBack = null;
  backButton?.offClick?.(closeAdminDialog);
  backButton?.hide?.();
}

function closeAdminDialog() {
  releaseTelegramBackButton();
  if (dialog()?.open) dialog().close();
}

function cancelScheduledSearch() {
  if (searchTimer !== null) window.clearTimeout(searchTimer);
  searchTimer = null;
}

function scheduleCandidateSearch(immediate = false) {
  cancelScheduledSearch();
  ++searchRequestId;
  candidates = [];
  candidate = null;
  pendingInvite = false;
  hasMoreCandidates = false;
  searchError = "";
  loadingSearch = false;
  renderCandidate();

  const value = $("admins-search-input")?.value.trim() || "";
  const groupId = $("admins-search-group")?.value || "";
  if ((!value && !groupId) || (value && !/^[0-9]+$/.test(value) && value.length < 2)) return;
  if (immediate) {
    void searchCandidate();
  } else {
    searchTimer = window.setTimeout(() => {
      searchTimer = null;
      void searchCandidate();
    }, SEARCH_DEBOUNCE_MS);
  }
}

async function searchCandidate(append = false) {
  if (!dialog()?.open || state.adminRole !== "owner" || busy || loadingSearch) return;
  const value = $("admins-search-input")?.value.trim() || "";
  const groupId = $("admins-search-group")?.value || "";
  if (!value && !groupId) return;
  const id = ++searchRequestId;
  const generation = dialogGeneration;
  const initData = state.initData;
  const isCurrent = () => state.initData === initData && id === searchRequestId && isCurrentDialog(generation);
  searchError = "";
  loadingSearch = true;
  renderCandidate();
  try {
    const params = new URLSearchParams({ offset: String(candidates.length) });
    if (value) params.set("search", value);
    if (groupId) params.set("study_group_id", groupId);
    const result = await api(`/admin/admin-candidates?${params}`);
    if (!isCurrent()) return;
    const found = Array.isArray(result?.items) ? result.items : [];
    candidates = append ? [...candidates, ...found] : found;
    hasMoreCandidates = result?.has_more === true;
    if (!candidates.length) searchError = "Зарегистрированные пользователи не найдены.";
  } catch (error) {
    if (handleAccessError(error, initData) || !isCurrent()) return;
    searchError = error.message;
  } finally {
    if (isCurrent()) {
      loadingSearch = false;
      renderCandidate();
    }
  }
}

async function mutateAdmin(action) {
  if (!canChangeRights()) return;
  const generation = dialogGeneration;
  const initData = state.initData;
  busy = true;
  operationError = "";
  renderDirectory();
  let written = false;
  try {
    await action();
    written = true;
  } catch (error) {
    if (state.initData !== initData || handleAccessError(error, initData)) return;
    operationError = error.message;
    if (isUnconfirmedWrite(error) || error.status === 409 || error.status === 404) {
      directoryState = "stale";
    }
  } finally {
    busy = false;
    if (state.initData === initData && state.adminRole === "owner") {
      pendingRevoke = null;
      pendingInvite = false;
      candidate = null;
      if (written || directoryState === "loading" || generation !== dialogGeneration) void refreshDirectory();
      else renderDirectory();
    }
  }
}

function handleAction(button) {
  const action = button.dataset.adminAction;
  if (action === "more-candidates") {
    void searchCandidate(true);
    return;
  }
  if (!canChangeRights()) return;
  if (action === "revoke") {
    pendingRevoke = Number(button.dataset.adminId);
    renderMembers();
  } else if (action === "cancel-revoke") {
    pendingRevoke = null;
    renderMembers();
  } else if (action === "confirm-revoke") {
    const id = Number(button.dataset.adminId);
    if (pendingRevoke === id && members.some((member) =>
      member.role === "admin" && Number(member.telegram_id) === id)) {
      void mutateAdmin(() => api(`/admin/admin-grants/${id}`, { method: "DELETE" }));
    }
  } else if (action === "invite") {
    const id = Number(button.dataset.adminId);
    const found = candidates.find((item) => Number(item.telegram_id) === id);
    if (members.some((item) => Number(item.telegram_id) === id)) return;
    if (!found || invitations.some((item) => item.status === "pending" && Number(item.target_telegram_id) === id)) return;
    candidate = found;
    pendingInvite = true;
    renderCandidate();
  } else if (action === "cancel-invite-confirm") {
    pendingInvite = false;
    renderCandidate();
  } else if (action === "confirm-invite" && pendingInvite && candidate) {
    const selected = candidate;
    void mutateAdmin(() => api("/admin/admin-invitations", {
      method: "POST",
      body: JSON.stringify({ target_telegram_id: selected.telegram_id }),
    }));
  } else if (action === "cancel-invite") {
    const id = Number(button.dataset.inviteId);
    if (invitations.some((invitation) => invitation.status === "pending" && Number(invitation.id) === id))
      void mutateAdmin(() => api(`/admin/admin-invitations/${id}/cancel`, { method: "POST" }));
  }
}

function resetDialog({ clearSnapshot = false } = {}) {
  cancelScheduledSearch();
  ++dialogGeneration;
  ++searchRequestId;
  releaseTelegramBackButton();
  pendingInvite = false;
  pendingRevoke = null;
  candidate = null;
  candidates = [];
  if (clearSnapshot) {
    members = [];
    invitations = [];
    hasDirectorySnapshot = false;
    clearTimeout(expiryTimer);
    ++directoryRequestId;
    directoryState = "initial";
    directoryError = "";
  }
  hasMoreCandidates = false;
  operationError = "";
  searchError = "";
  loadingSearch = false;
  renderDirectory();
}

export function bindAdminControls() {
  // A tab switch may report the same return through multiple browser events.
  let checkedOnReturn = false;
  const leave = () => { checkedOnReturn = false; };
  const checkOnReturn = () => {
    if (document.hidden) return leave();
    if (checkedOnReturn) return;
    checkedOnReturn = true;
    invalidateDirectory();
  };
  document.addEventListener("visibilitychange", checkOnReturn);
  window.addEventListener("focus", checkOnReturn);
  window.addEventListener("blur", leave);
  try {
    telegramWebApp()?.onEvent?.("activated", checkOnReturn);
    telegramWebApp()?.onEvent?.("deactivated", leave);
  } catch { /* Older clients. */ }
  window.addEventListener("online", invalidateDirectory);
  window.addEventListener("offline", markDirectoryStale);
  $("admins-open")?.addEventListener("click", () => {
    if (state.adminRole !== "owner" || !canUseApi() || dialog()?.open) return;
    ++dialogGeneration;
    opener = document.activeElement;
    const overlay = dialog();
    overlay.showModal();
    $("admins-close")?.focus();
    telegramBack = telegramWebApp()?.BackButton;
    telegramBack?.onClick?.(closeAdminDialog);
    telegramBack?.show?.();
    renderDirectory();
    scheduleCandidateSearch(true);
  });
  $("admins-close")?.addEventListener("click", closeAdminDialog);
  $("admins-refresh")?.addEventListener("click", () => void refreshDirectory());
  $("admins-search-input")?.addEventListener("input", () => scheduleCandidateSearch());
  $("admins-search-group")?.addEventListener("change", () => scheduleCandidateSearch(true));
  dialog()?.addEventListener("click", (event) => {
    const button = event.target.closest?.("[data-admin-action]");
    if (button && !button.disabled) handleAction(button);
  });
  dialog()?.addEventListener("cancel", releaseTelegramBackButton);
  dialog()?.addEventListener("close", () => {
    if (dialog()?.open) return;
    resetDialog();
    if (opener?.isConnected && !opener.classList.contains("hidden")) opener.focus();
    opener = null;
  });
}

export async function initAdminControls() {
  if (!canUseApi()) return;
  const initData = state.initData;
  let actorId = null;
  try {
    const me = await api("/admin/me");
    if (state.initData !== initData) return;
    actorId = me.telegram_user_id;
    state.adminRole = me.role === "owner" ? "owner" : "admin";
  } catch {
    if (state.initData !== initData) return;
    state.adminRole = null;
  }
  $("admins-open")?.classList.toggle("hidden", state.adminRole !== "owner");
  if (state.adminRole === "owner") {
    renderAdminGroups();
    void refreshDirectory();
  }
  return actorId;
}
