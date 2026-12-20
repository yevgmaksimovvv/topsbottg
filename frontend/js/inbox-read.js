export function createInboxReadProgress({ getView, canRead, visibleIncomingIds, onSaved, handleRequestError }) {
  const progress = {
    readController: null,
    readThrough: 0,
    firstUnread: null,
    seenIncoming: new Set(),
  };

  function unreadIncoming(messages, oldestId) {
    const { firstUnread, readThrough } = progress;
    if (firstUnread === null) return [];
    // The first unread message may still be on an unopened page. If the marker
    // has since advanced, the loaded interval must reach that newer boundary.
    if (!messages.some((message) => message.id === firstUnread) &&
        !(firstUnread <= readThrough && oldestId !== null && oldestId <= readThrough)) {
      return [];
    }
    return messages.filter((message) => message.direction === "incoming" && message.id > readThrough);
  }

  async function markRead() {
    const { client, conversationId, messages, oldestId, blocked } = getView();
    if (!client || conversationId == null || !canRead()) return;
    for (const id of visibleIncomingIds()) {
      if (id > progress.readThrough) progress.seenIncoming.add(id);
    }
    if (blocked || progress.readController) return;
    let lastSeen = null;
    for (const message of unreadIncoming(messages, oldestId)) {
      if (!progress.seenIncoming.has(message.id)) break;
      lastSeen = message.id;
    }
    if (lastSeen === null) return;
    const controller = new AbortController();
    progress.readController = controller;
    const isCurrent = () => {
      const view = getView();
      return !controller.signal.aborted && client === view.client && conversationId === view.conversationId;
    };
    let saved = false;
    try {
      const result = await client.read(conversationId, lastSeen, { signal: controller.signal });
      if (!isCurrent()) return;
      if (Number(result.last_read_message_id) <= progress.readThrough) return;
      advance(result.last_read_message_id);
      onSaved();
      saved = true;
    } catch (error) {
      if (isCurrent() && error?.name !== "AbortError") handleRequestError(error);
    } finally {
      if (progress.readController === controller) progress.readController = null;
      if (saved) void markRead();
    }
  }

  function advance(through) {
    progress.readThrough = through;
    for (const id of progress.seenIncoming) {
      if (id <= through) progress.seenIncoming.delete(id);
    }
  }

  function reconcilePage({ last_read_message_id: through, first_unread_message_id: firstUnread }, continuous) {
    if (!continuous) progress.seenIncoming.clear();
    const knownId = (id) => id === null || (Number.isSafeInteger(id) && id > 0);
    progress.firstUnread = knownId(through) && knownId(firstUnread) ? firstUnread : null;
    if (!knownId(through) || through <= progress.readThrough) return false;
    advance(through);
    return true;
  }

  function reset() {
    progress.readController?.abort();
    progress.readController = null;
    progress.readThrough = 0;
    progress.firstUnread = null;
    progress.seenIncoming.clear();
  }

  return { markRead, reconcilePage, reset, unreadIncoming };
}
