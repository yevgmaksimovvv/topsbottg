import { escapeHtml } from "./utils.js";

export const el = (id) => document.getElementById(id);
export const text = (value) => escapeHtml(String(value ?? ""));
export const label = (user) => user?.full_name || "Пользователь";
export function status(nodeId, message) {
  const node = el(nodeId);
  if (node) node.textContent = message || "";
}
