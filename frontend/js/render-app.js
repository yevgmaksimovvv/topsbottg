import { renderAuthState } from "./telegram.js";
import {
  renderActionState,
  renderCurrentPayout,
  renderNotifications,
  renderPreview,
  renderPayouts,
} from "./render-common.js";
import { renderRecipients } from "./render-recipients.js";
import { renderUsers } from "./render-users.js";
import { canUseApi, clearNotification, setToast, state, $ } from "./store.js";
const titles = {
  composer: "Создать выплату",
  users: "Выбор пользователей",
  recipients: "Получатели",
  payouts: "История выплат",
};
export function renderNavigation() {
  document.querySelectorAll("[data-screen]").forEach((el) => {
    el.hidden = el.dataset.screen !== state.activeMobileView;
  });
  document.querySelectorAll("[data-mobile-view]").forEach((el) => {
    const active = el.dataset.mobileView === state.activeMobileView;
    el.classList.toggle("active", active);
    el.setAttribute("aria-pressed", String(active));
  });
  const title = $("screen-title");
  if (title) title.textContent = titles[state.activeMobileView] || "Выплаты";
  const selectedId = Number(state.selectedPayoutId);
  const detailId = Number(state.selectedPayoutDetail?.payout?.id);
  const payoutId = canUseApi() && state.activeMobileView === "users" && selectedId === detailId
    ? selectedId
    : null;
  const notice = state.notification;
  if (notice?.dismissOnView === state.activeMobileView || (notice?.payoutId && notice.payoutId !== payoutId)) {
    clearNotification();
  }
  const payoutNotice = state.deferredPayoutNotices.get(payoutId);
  if (payoutNotice) {
    state.deferredPayoutNotices.delete(payoutId);
    setToast(payoutNotice.message, payoutNotice.kind, { payoutId });
  }
  renderNotifications();
  renderActionState();
}
export function renderApp() {
  if (!state.initData) document.querySelector("#confirm-dialog[open][data-pending]")?.close();
  renderAuthState();
  renderPreview();
  renderUsers();
  renderCurrentPayout();
  renderRecipients();
  renderPayouts();
  renderNavigation();
}
