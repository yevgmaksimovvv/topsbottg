import { SEARCH_DEBOUNCE_MS } from "./constants.js";
import { el, label, status, text } from "./inbox-dom.js";

const time = (value) => {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? ""
    : new Intl.DateTimeFormat("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }).format(date);
};

// A fixed window batches a live burst without waiting for the stream to go quiet.
const LIST_REFRESH_MS = 100;
const CONVERSATION_PAGE_SIZE = 50;

export function createInboxList({ getClient, isOpen, canRefresh, handleRequestError }) {
  const listState = {
    rows: [],
    nextCursor: null,
    generation: 0,
    loading: false,
    error: "",
    controller: null,
    depth: 1,
    retry: null,
    anchor: null,
    refreshTimer: null,
    refreshPending: false,
    query: "",
    group: "",
    searchTimer: null,
  };

  function renderConversations() {
    const list = el("inbox-conversations");
    if (!list) return;
    const focusedId = document.activeElement?.dataset.inboxConversation;
    const anchor = rememberListPosition();
    list.innerHTML = listState.rows.map((item) => {
      const user = item.user || {};
      const last = item.last_message;
      const snippet = typeof last === "string" ? last
        : last?.text || last?.caption || (last?.kind ? "Вложение" : "Сообщений пока нет");
      const unread = Math.max(0, Number(item.unread_count) || 0);
      return '<button type="button" class="inbox-conversation" data-inbox-conversation="' + Number(item.id) + '">' +
        '<span class="inbox-row-heading"><strong>' + text(label(user)) + '</strong>' +
        '<time>' + text(time(item.last_message_at)) + '</time></span>' +
        (user.study_group_name ? '<span class="inbox-row-subtitle">' + text(user.study_group_name) + '</span>' : "") +
        '<span class="inbox-row-bottom"><span class="inbox-snippet">' + text(snippet) + '</span>' +
        (unread ? '<span class="inbox-count" aria-label="Непрочитанных: ' + unread + '">' + (unread > 99 ? "99+" : unread) + '</span>' : "") +
        '</span></button>';
    }).join("");
    restoreListPosition(anchor);
    if (focusedId) {
      const row = list.querySelector('[data-inbox-conversation="' + focusedId + '"]');
      const viewport = list.getBoundingClientRect();
      const bounds = row?.getBoundingClientRect();
      // Transfer to the list itself when retaining focus would leave Enter acting on a hidden row.
      const target = bounds && bounds.bottom > viewport.top && bounds.top < viewport.bottom ? row : list;
      target.focus({ preventScroll: true });
    }
  }

  function rememberListPosition() {
    const list = el("inbox-conversations");
    if (el("inbox-list-screen").hidden) return listState.anchor;
    const top = list.getBoundingClientRect().top;
    const row = list.scrollTop > 0
      ? [...list.children].find((item) => item.getBoundingClientRect().bottom > top)
      : null;
    listState.anchor = {
      id: row?.dataset.inboxConversation,
      offset: row ? row.getBoundingClientRect().top - top : 0,
      scrollTop: list.scrollTop,
    };
    return listState.anchor;
  }

  function restoreListPosition(anchor = listState.anchor) {
    if (!anchor || el("inbox-list-screen").hidden) return;
    const list = el("inbox-conversations");
    const row = list.querySelector('[data-inbox-conversation="' + anchor.id + '"]');
    list.scrollTop = row
      ? list.scrollTop + row.getBoundingClientRect().top - list.getBoundingClientRect().top - anchor.offset
      : anchor.scrollTop;
  }

  function paintListStatus() {
    const more = el("inbox-more");
    more?.classList.toggle("hidden", !listState.nextCursor);
    if (more) more.disabled = listState.loading;
    el("inbox-list-retry")?.classList.toggle("hidden", !listState.error);
    status("inbox-list-status", listState.loading
      ? (listState.rows.length ? "" : "Загружаем диалоги…")
      : listState.error || (listState.rows.length ? "" : "Диалогов пока нет."));
  }

  function clearListRefresh() {
    clearTimeout(listState.refreshTimer);
    listState.refreshTimer = null;
    listState.refreshPending = false;
  }

  function scheduleListRefresh() {
    listState.refreshPending = true;
    if (listState.loading || listState.refreshTimer !== null) return;
    listState.refreshTimer = window.setTimeout(() => {
      listState.refreshTimer = null;
      if (listState.refreshPending && canRefresh()) {
        void loadConversations();
      }
    }, LIST_REFRESH_MS);
  }

  function cancelListRequest() {
    ++listState.generation;
    listState.controller?.abort();
    listState.controller = null;
    listState.loading = false;
    clearTimeout(listState.searchTimer);
    clearListRefresh();
  }

  function resetList({ debounce = false } = {}) {
    clear();
    if (debounce) {
      listState.loading = true;
      paintListStatus();
      listState.searchTimer = window.setTimeout(() => {
        listState.loading = false;
        void loadConversations();
      }, SEARCH_DEBOUNCE_MS);
    } else {
      void loadConversations();
    }
  }

  function clear() {
    cancelListRequest();
    listState.rows = [];
    listState.nextCursor = null;
    listState.depth = 1;
    listState.error = "";
    listState.retry = null;
    listState.anchor = null;
    el("inbox-conversations")?.replaceChildren();
  }

  async function loadConversations(mode = "refresh", depth = listState.depth + Number(mode === "more")) {
    if (!getClient() || !isOpen() || listState.loading || (mode === "more" && !listState.nextCursor)) return;
    const generation = ++listState.generation;
    const client = getClient();
    const controller = new AbortController();
    listState.controller = controller;
    const options = { query: listState.query, study_group_id: listState.group, limit: CONVERSATION_PAGE_SIZE,
      signal: controller.signal };
    const isCurrent = () => generation === listState.generation && client === getClient() &&
      !controller.signal.aborted && isOpen();

    if (mode === "refresh") clearListRefresh();
    listState.loading = true;
    listState.error = "";
    paintListStatus();
    try {
      const append = mode === "more";
      let restarted = false;
      let cursor = append ? listState.nextCursor : null;
      let pagesLeft = append ? 1 : depth;
      let byId = new Map((append ? listState.rows : []).map((item) => [item.id, item]));
      do {
        try {
          const response = await client.conversations({ ...options, cursor });
          if (!isCurrent()) return;
          for (const item of response.items || []) byId.set(item.id, item);
          cursor = response.next_cursor ?? null;
          pagesLeft = cursor ? pagesLeft - 1 : 0;
        } catch (error) {
          if (!isCurrent() || restarted || !cursor ||
              !error?.invalidCursor) throw error;
          // An expired cursor cannot be combined with rows from a new snapshot.
          restarted = true;
          mode = "refresh";
          cursor = null;
          pagesLeft = depth;
          byId = new Map();
        }
      } while (pagesLeft > 0);
      listState.rows = [...byId.values()];
      listState.nextCursor = cursor;
      listState.depth = depth;
      renderConversations();
    } catch (error) {
      if (isCurrent() && error?.name !== "AbortError" && !handleRequestError(error)) {
        listState.error = error?.message || "Не удалось загрузить диалоги.";
        listState.retry = { mode, depth };
      }
    } finally {
      if (isCurrent()) {
        listState.controller = null;
        listState.loading = false;
        paintListStatus();
        if (listState.refreshPending) scheduleListRefresh();
      }
    }
  }

  function resume({ reset = false } = {}) {
    if (reset) resetList();
    else if (listState.loading) scheduleListRefresh();
    else void loadConversations();
  }

  function find(id) {
    return listState.rows.find((item) => Number(item.id) === Number(id));
  }

  function bind(openConversation) {
    el("inbox-search")?.addEventListener("input", (event) => {
      listState.query = event.target.value;
      resetList({ debounce: true });
    });
    el("inbox-group")?.addEventListener("change", (event) => {
      listState.group = event.target.value;
      resetList();
    });
    el("inbox-more")?.addEventListener("click", () => void loadConversations("more"));
    el("inbox-list-retry")?.addEventListener("click", () => {
      if (listState.retry) void loadConversations(listState.retry.mode, listState.retry.depth);
    });
    el("inbox-conversations")?.addEventListener("keydown", (event) => {
      const list = event.currentTarget;
      if (event.target !== list || event.key !== "Tab" || event.shiftKey) return;
      const viewport = list.getBoundingClientRect();
      const row = [...list.children].find((item) => {
        const bounds = item.getBoundingClientRect();
        return bounds.top >= viewport.top && bounds.bottom <= viewport.bottom;
      });
      if (row) {
        event.preventDefault();
        row.focus({ preventScroll: true });
      }
    });
    el("inbox-conversations")?.addEventListener("click", (event) => {
      const row = event.target.closest("[data-inbox-conversation]");
      if (!row) return;
      const item = find(row.dataset.inboxConversation);
      if (item) void openConversation(item, event.detail === 0);
    });
  }

  return {
    bind, clear, find, resume, scheduleRefresh: scheduleListRefresh,
    cancel: cancelListRequest, rememberPosition: rememberListPosition, restorePosition: restoreListPosition,
    get group() { return listState.group; },
  };
}
