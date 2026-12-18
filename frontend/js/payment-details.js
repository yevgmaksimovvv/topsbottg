export function paymentSnapshotText(snapshot) {
  if (!snapshot) return "";
  if (typeof snapshot === "string") return snapshot;
  if (typeof snapshot.raw_payment_details === "string")
    return snapshot.raw_payment_details;
  return Object.entries(snapshot)
    .filter(([, value]) => value != null && value !== "")
    .map(([key, value]) => `${key}: ${value}`)
    .join("\n");
}

const separator = String.raw`[\p{Zs}\t().\p{Dash}]`;
const numericFragment = new RegExp(
  String.raw`(?:\+${separator}*)?\d(?:${separator}*\d)*`,
  "gu",
);
const phoneLabels = String.raw`тел(?:ефон\p{L}*)?|моб(?:ильн\p{L}*)?|phone(?:_number)?|mobile`;
const otherLabels = [
  String.raw`карт\p{L}*|сч[её]т\p{L}*|инн|сумм\p{L}*|бик|фио`,
  String.raw`telegram(?:[ _-]+(?:user[ _-]+)?id)?|user_id|(?:recipient_)?full_name|bank_name|reply`,
  String.raw`card(?:_number)?|account(?:_number)?|inn|amount|tax_id`,
].join("|");
const phoneLabel = new RegExp(`^(?:${phoneLabels})$`, "iu");
const extensionLabel = String.raw`доб(?:авочн\p{L}*)?|ext(?:ension)?`;
const fieldLabel = new RegExp(
  String.raw`(?<![\p{L}\p{N}_])(?:${phoneLabels}|${otherLabels}|${extensionLabel})(?![\p{L}\p{N}_])`,
  "giu",
);
const amountUnit = /^[\p{Zs}\t]*(?:₽|руб\p{L}*(?!\p{L})|RUB\b)/iu;
const parentheticalNonPhoneLabel = new RegExp(
  String.raw`^[\p{Zs}\t]*\([\p{Zs}\t]*(?:${otherLabels})[\p{Zs}\t]*\)`,
  "iu",
);

export function extractPaymentPhone(text) {
  const phones = new Set();
  let heading;
  for (const line of text.split(/\r\n|[\r\n\v\f\u0085\u2028\u2029]/u)) {
    const labels = [...line.matchAll(fieldLabel)];
    let labelIndex = 0;
    let label = heading;
    const lastLabel = labels.at(-1);
    heading = lastLabel && /^\s*:\s*$/.test(line.slice(lastLabel.index + lastLabel[0].length))
      ? lastLabel[0]
      : undefined;
    for (const { 0: fragment, index } of line.matchAll(numericFragment)) {
      while (labelIndex < labels.length && labels[labelIndex].index < index)
        label = labels[labelIndex++][0];
      if (label && !phoneLabel.test(label)) continue;

      const before = line.slice(0, index);
      const after = line.slice(index + fragment.length);
      if (/[\p{L}\p{N}_+]$/u.test(before) || /^[\p{L}\p{N}_]/u.test(after))
        continue;
      if (amountUnit.test(after) || parentheticalNonPhoneLabel.test(after)) continue;

      // Validate the entire fragment before considering any shorter format.
      const digits = fragment.replace(/\D/g, "");
      if (fragment.startsWith("+")) {
        if (/^7\d{10}$/.test(digits)) phones.add(`+${digits}`);
      } else if (/^[78]\d{10}$/.test(digits)) {
        phones.add(`+7${digits.slice(1)}`);
      } else if (/^9\d{9}$/.test(digits)) {
        phones.add(`+7${digits}`);
      }
    }
  }

  if (phones.size === 1) return { status: "unique", phone: [...phones][0] };
  return { status: phones.size ? "ambiguous" : "missing" };
}

export function extractPaymentSnapshotPhone(snapshot) {
  if (
    typeof snapshot === "string" ||
    typeof snapshot?.raw_payment_details === "string"
  ) return extractPaymentPhone(paymentSnapshotText(snapshot));
  // Legacy snapshots display all fields. Only the historical phone field is a phone source.
  return extractPaymentPhone(paymentSnapshotText({ phone: snapshot?.phone }));
}
