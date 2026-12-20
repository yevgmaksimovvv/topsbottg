export const MAX_ATTACHMENT_BYTES = 20_000_000;
export const MAX_PHOTO_BYTES = 10 * 1024 * 1024;

const bytesFormat = new Intl.NumberFormat("ru-RU");
export function fileSize(size, kind, limit = MAX_ATTACHMENT_BYTES) {
  if (size == null) return "";
  if (size > limit) return bytesFormat.format(size) + " Б";
  const photo = kind === "photo";
  const base = photo ? 1024 : 1000;
  if (size < base) return size + " Б";
  if (size < base * base) return (size / base).toFixed(1) + (photo ? " КиБ" : " КБ");
  return (size / (base * base)).toFixed(1) + (photo ? " МиБ" : " МБ");
}
