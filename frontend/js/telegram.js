import { canUseApi, state } from "./store.js";

export function telegramWebApp() {
  return window.Telegram?.WebApp || null;
}

const BLACK = [0, 0, 0];
const WHITE = [255, 255, 255];
// Allow for channel rounding when browsers paint the mixed backgrounds.
const MIN_TEXT_CONTRAST = 4.55;

function rgb(value, fallback) {
  const hex = typeof value === "string" && /^#[0-9a-f]{6}$/i.test(value) ? value : fallback;
  return [1, 3, 5].map((start) => parseInt(hex.slice(start, start + 2), 16));
}

function mix(color, base, amount) {
  return color.map((channel, index) => channel * amount + base[index] * (1 - amount));
}

function luminance(color) {
  const [red, green, blue] = color.map((channel) => {
    const srgb = channel / 255;
    return srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * red + 0.7152 * green + 0.0722 * blue;
}

function contrast(color, background) {
  const ink = luminance(color) + 0.05;
  const paper = luminance(background) + 0.05;
  return Math.max(ink, paper) / Math.min(ink, paper);
}

function readable(color, backgrounds, fallback) {
  const meetsContrast = (ink) => backgrounds.every((background) =>
    contrast(ink, background) >= MIN_TEXT_CONTRAST);
  if (meetsContrast(color)) return color;
  for (let step = 1; step <= 20; step++) {
    const candidate = mix(fallback, color, step / 20).map(Math.round);
    if (meetsContrast(candidate)) return candidate;
  }
  return fallback;
}

function inkOnFill(ink, fill) {
  // At least one of black and white reaches 4.5:1 on every opaque sRGB fill.
  if (contrast(ink, fill) >= 4.5) return ink;
  return contrast(BLACK, fill) >= contrast(WHITE, fill) ? BLACK : WHITE;
}

export function setThemeVariables() {
  const webApp = telegramWebApp();
  const dark = webApp?.colorScheme === "dark";
  const params = webApp?.themeParams || {};
  const root = document.documentElement;
  root.dataset.theme = dark ? "dark" : "light";

  const defaultBg = dark ? "#192229" : "#F4F6F8";
  const defaultSurface = dark ? "#27323B" : "#FFFFFF";
  const defaultField = dark ? "#202A32" : "#F0F3F6";
  const defaultAccent = dark ? "#59A8E8" : "#267FC1";
  const accentFill = rgb(params.button_color, defaultAccent);
  const button = rgb(params.button_color, dark ? defaultAccent : "#1D6EA6");
  const buttonInk = rgb(params.button_text_color, dark ? "#10212D" : "#FFFFFF");
  const pole = dark ? WHITE : BLACK;
  const warning = rgb(null, dark ? "#EDBD58" : "#805900");
  let bg = rgb(params.bg_color, defaultBg);
  let surface = rgb(params.secondary_bg_color, defaultSurface);
  let field = rgb(params.section_bg_color, defaultField);

  // Match the sRGB mixes in styles.css, including the quote over an outgoing bubble.
  const backgroundsFor = () => {
    const outgoing = mix(accentFill, surface, 0.17);
    return [
      bg, surface, field, mix(surface, bg, 0.70), mix(field, bg, 0.65),
      mix(accentFill, bg, 0.12), mix(accentFill, surface, 0.10),
      outgoing, mix(accentFill, surface, 0.07), mix(accentFill, outgoing, 0.07),
      mix(warning, surface, 0.14),
    ];
  };
  if (backgroundsFor().some((background) => contrast(pole, background) < MIN_TEXT_CONTRAST)) {
    // Conflicting surfaces cannot share a readable ink. Keep a coherent surface palette.
    bg = rgb(null, defaultBg);
    surface = rgb(null, defaultSurface);
    field = rgb(null, defaultField);
  }
  const backgrounds = backgroundsFor();
  const normalInk = (value, fallback) => readable(rgb(value, fallback), backgrounds, pole);
  const danger = normalInk(params.destructive_text_color, dark ? "#FF747E" : "#B42332");
  const colors = {
    bg, surface, field, danger,
    text: normalInk(params.text_color, dark ? "#EDF2F6" : "#17212B"),
    muted: normalInk(params.hint_color, dark ? "#B0BEC9" : "#52616F"),
    accent: readable(accentFill, backgrounds, pole),
    "accent-fill": accentFill,
    "accent-contrast": inkOnFill(buttonInk, accentFill),
    "button-bg": button,
    "button-contrast": inkOnFill(buttonInk, button),
    success: normalInk(null, dark ? "#53C98B" : "#14703E"),
    warning: readable(warning, backgrounds, pole),
    "warning-tint": warning,
    "danger-contrast": inkOnFill(WHITE, danger),
  };
  for (const [name, channels] of Object.entries(colors))
    root.style.setProperty(`--${name}`, `rgb(${channels.join(", ")})`);
  root.style.setProperty("--border", dark ? "rgba(255,255,255,.09)" : "rgba(0,0,0,.10)");
}

export function syncViewportVariables() {
  const webApp = telegramWebApp();
  const root = document.documentElement.style;
  const visualViewport = window.visualViewport;
  const visibleHeight = visualViewport?.height || window.innerHeight;
  const height = Math.round(Math.min(webApp?.viewportHeight || visibleHeight, visibleHeight));
  // Update the dialog's desktop height here so the inbox can read its prior scroll position.
  root.setProperty("--app-layout-height", `${window.innerHeight}px`);
  root.setProperty("--app-viewport-height", `${height}px`);
  const keyboardInset = visualViewport
    ? Math.max(
        0,
        Math.round(
          window.innerHeight - visualViewport.height - visualViewport.offsetTop,
        ),
      )
    : 0;
  root.setProperty("--keyboard-inset-bottom", `${keyboardInset}px`);
  const safe = Math.max(0, Number(webApp?.safeAreaInset?.bottom) || 0);
  const contentSafe = Math.max(
    0,
    Number(webApp?.contentSafeAreaInset?.bottom) || 0,
  );
  root.setProperty("--tg-safe-area-inset-bottom", `${safe}px`);
  root.setProperty("--tg-content-safe-area-inset-bottom", `${contentSafe}px`);
}

export function bindTelegramViewportEvents(onChange = syncViewportVariables) {
  const webApp = telegramWebApp();
  const sync = () => onChange();
  sync();
  for (const eventName of [
    "viewportChanged",
    "safeAreaChanged",
    "contentSafeAreaChanged",
  ]) {
    try {
      webApp?.onEvent?.(eventName, sync);
    } catch {
      /* Older Telegram clients may not support this event. */
    }
  }
  try {
    webApp?.onEvent?.("themeChanged", () => {
      setThemeVariables();
      sync();
    });
  } catch {
    /* Optional Telegram event. */
  }
  window.addEventListener("resize", sync, { passive: true });
  window.visualViewport?.addEventListener("resize", sync, { passive: true });
  window.visualViewport?.addEventListener("scroll", sync, { passive: true });
}

export function renderAuthState() {
  const banner = document.getElementById("auth-banner");
  if (!banner) return;
  const message = canUseApi()
    ? ""
    : state.authStatus === "telegram_missing_init_data"
      ? "Telegram не передал данные авторизации. Откройте Mini App через кнопку бота."
      : "Откройте приложение через Telegram, чтобы загрузить данные.";
  banner.textContent = message;
  banner.classList.toggle("hidden", !message);
}
