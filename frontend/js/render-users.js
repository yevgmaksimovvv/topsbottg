import { state, canUseApi, $, payoutSendMode, payoutSendRecipientCount, pendingPayoutSend } from "./store.js";
import { escapeHtml, plural } from "./utils.js";
import { renderActionState } from "./render-common.js";
function userGroupLabel(user) {
  return user.study_group?.code ? `Группа: ${user.study_group.code}` : "Группа не указана";
}

function userMarkup(user, locked) {
  const id = Number(user.id),
    selected = state.selectedUsers.has(id);
  return `<label class="user-row${selected ? " selected" : ""}${locked ? " is-locked" : ""}" data-user-row="${id}"><span class="user-identity"><span class="user-name">${escapeHtml(user.full_name || "")}</span><span class="user-group">${escapeHtml(userGroupLabel(user))}</span><span class="user-membership hidden">Уже в выплате</span></span><input type="checkbox" data-user-id="${id}" aria-label="Выбрать ${escapeHtml(user.full_name || "")}" ${selected ? "checked" : ""} ${locked ? "disabled" : ""}></label>`;
}

function renderStudyGroupFilter() {
  const dropdown = $("users-group-filter");
  if (!dropdown) return;
  const key = JSON.stringify(state.studyGroups);
  if (dropdown.dataset.groupsKey !== key) {
    const options = [new Option("Все группы", "")];
    for (const group of state.studyGroups) {
      options.push(new Option(group.code, String(group.id)));
    }
    if (
      state.usersStudyGroupId &&
      !state.studyGroups.some((group) => String(group.id) === state.usersStudyGroupId)
    ) {
      options.push(new Option("Ранее выбранная группа", state.usersStudyGroupId));
    }
    dropdown.replaceChildren(...options);
    dropdown.dataset.groupsKey = key;
  }
  dropdown.value = state.usersStudyGroupId;
  dropdown.disabled = !canUseApi();
  const disclosure = $("selected-study-group");
  const groupName = $("selected-study-group-name");
  const selected = dropdown.value ? dropdown.selectedOptions[0]?.textContent : "";
  if (selected !== groupName.textContent) {
    disclosure.open = false;
    groupName.textContent = selected || "";
  }
  disclosure.classList.toggle("hidden", !selected || dropdown.disabled);
  const status = $("study-groups-state");
  if (status) status.textContent = state.studyGroupsLoadError || "";
}
export function renderUsersInto() {
  const root = $("users-list");
  if (!root) return;
  const payout = state.selectedPayoutDetail?.payout;
  $("users-open-history")?.classList.toggle("hidden", Boolean(state.selectedPayoutId));
  const mode = payoutSendMode();
  const intent = pendingPayoutSend();
  const locked = !mode || state.loading.sendPayout || Boolean(intent);
  const draft = payout?.status === "draft";
  const members = new Map(state.recipients.map((recipient) => [Number(recipient.user_id), recipient.status]));
  const note = $("users-lock-note");
  if (note) {
    note.textContent = state.loading.recipients ? "Загрузка состава выплаты…"
      : state.recipientsLoadError ? "Состав выплаты недоступен. Выберите выплату заново в истории."
        : !payout ? "Сначала выберите выплату в истории."
          : !mode ? "Состав выплаты сейчас недоступен для изменения." : "";
    note.classList.toggle("hidden", !note.textContent);
  }
  const list = state.users,
    ids = list.map((u) => String(Number(u.id))),
    old = (root.dataset.userIds || "").split(",").filter(Boolean),
    append =
      old.length > 0 &&
      ids.length > old.length &&
      old.every((id, i) => ids[i] === id);
  if (append)
    root.insertAdjacentHTML(
      "beforeend",
      list
        .slice(old.length)
        .map((u) => userMarkup(u, locked))
        .join(""),
    );
  else if (ids.join(",") !== old.join(",")) {
    root.innerHTML = list.map((u) => userMarkup(u, locked)).join("");
  }
  for (const user of list) {
    const id = Number(user.id);
    const row = root.querySelector(`[data-user-row="${id}"]`);
    const checkbox = row?.querySelector("input[data-user-id]");
    const member = members.has(id);
    const savedInDraft = draft && members.get(id) === "pending";
    const selected = draft && member ? savedInDraft : state.selectedUsers.has(id);
    const membership = row?.querySelector(".user-membership");
    if (membership) {
      membership.classList.toggle("hidden", !member);
      membership.textContent = draft
        ? (savedInDraft ? "В черновике" : "Исключён из рассылки")
        : "Уже в выплате";
    }
    row?.classList.toggle("is-locked", locked || member);
    if (checkbox) checkbox.checked = selected;
    row?.classList.toggle("selected", selected);
    const name = row?.querySelector(".user-name");
    if (name && name.textContent !== (user.full_name || ""))
      name.textContent = user.full_name || "";
    const group = row?.querySelector(".user-group");
    if (group && group.textContent !== userGroupLabel(user))
      group.textContent = userGroupLabel(user);
    if (checkbox) {
      checkbox.disabled = locked || member;
      checkbox.setAttribute(
        "aria-label",
        member && draft ? `${user.full_name || ""} · ${membership?.textContent}` : `Выбрать ${user.full_name || ""}`,
      );
    }
  }
  root.dataset.userIds = ids.join(",");
  root.dataset.payoutId = String(state.selectedPayoutId ?? "");
  root.dataset.selectedUsers = [...state.selectedUsers].sort((a, b) => a - b).join(",");
  const count = $("selected-count");
  if (count) {
    const total = intent?.count ?? payoutSendRecipientCount(draft ? "initial" : mode);
    count.textContent = `${total} ${plural(total, "получатель", "получателя", "получателей")}`;
  }
  const clear = document.querySelector('[data-action="clear-selection"]');
  if (clear) {
    clear.disabled = Boolean(intent) || !state.selectedUsers.size;
    clear.classList.toggle("hidden", Boolean(intent));
  }
  renderActionState();
  document
    .querySelector('[data-action="load-more-users"]')
    ?.classList.toggle("hidden", !state.usersHasMore);
  const status = $("users-state");
  if (status)
    status.textContent =
      state.loading.users && !list.length
        ? "Загрузка пользователей…"
        : state.usersLoadError
          ? `Не удалось загрузить пользователей: ${state.usersLoadError}. Измените запрос или попробуйте ещё раз.`
          : !list.length
            ? canUseApi()
              ? "Пользователи не найдены."
              : "Откройте приложение через Telegram, чтобы загрузить пользователей."
            : "";
  const more = $("users-more-state");
  if (more)
    more.textContent =
      state.loading.users && list.length
        ? "Загружаем…"
        : state.usersLoadError && list.length
          ? "Не удалось загрузить страницу. Загрузите ещё раз."
          : canUseApi() && !state.usersHasMore && list.length
            ? "Больше результатов нет."
            : "";
}
export function renderUsers() {
  renderStudyGroupFilter();
  renderUsersInto();
}
