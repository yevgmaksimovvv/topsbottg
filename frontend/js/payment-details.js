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
const fieldDelimiter = /[;|]|,(?![\p{Zs}\t]*(?:₽|руб(?:л\p{L}*)?\.?|RUB)[\p{Zs}\t]*:)/iu;
const headingQualifier = String.raw`получателя|отправителя|организации|компании|банка|плательщика|перевода`;
const standaloneHeading = new RegExp(
  [
    String.raw`^(?:(?:номер|№)\s*)?(${phoneLabels}|${otherLabels}|${extensionLabel})\.?`,
    String.raw`(?:\s+(?:${headingQualifier}))?`,
    String.raw`(?:,\s*(?:₽|руб(?:л\p{L}*)?\.?|RUB)|\s*\(\s*(?:\d+\s+цифр\p{L}*|${headingQualifier})\s*\))?`,
    String.raw`\s*:?$`,
  ].join(""),
  "iu",
);
const labelAnnotation = /\([^()]*\p{L}[^()]*\)(?=[\p{Zs}\t]*:)/gu;
const amountUnit = /^[\p{Zs}\t]*(?:₽|руб\p{L}*(?!\p{L})|RUB\b)/iu;
const suffixNonPhoneLabel = new RegExp(
  [
    String.raw`^\)*[\p{Zs}\t]*(?:`,
    String.raw`\([\p{Zs}\t]*(?:${otherLabels})(?![\p{L}\p{N}_])[^()]*\)|`,
    String.raw`[\p{Dash}:][\p{Zs}\t]*(?:${otherLabels})(?![\p{L}\p{N}_])|`,
    String.raw`(?:${otherLabels})\.?[\p{Zs}\t]*(?=$|[,;|]))`,
  ].join(""),
  "iu",
);

export function extractPaymentPhone(text) {
  const phones = new Set();
  let heading;
  for (const source of text.split(/\r\n|[\r\n\v\f\u0085\u2028\u2029]/u)) {
    if (!source.trim()) continue;
    // A parenthetical qualifier before a colon is part of the field label.
    const line = source.replace(labelAnnotation, (annotation) => annotation.replace(/\d/g, " "));
    const fragments = [...line.matchAll(numericFragment)];
    if (!fragments.length) {
      const field = source.split(fieldDelimiter).at(-1).trim();
      heading = field.match(standaloneHeading)?.[1];
      continue;
    }

    let previousEnd = 0;
    for (const { 0: fragment, index } of fragments) {
      const field = line.slice(previousEnd, index).split(fieldDelimiter);
      const label = [...field.at(-1).matchAll(fieldLabel)].at(-1)?.[0]
        ?? (previousEnd === 0 && field.length === 1 ? heading : undefined);
      previousEnd = index + fragment.length;
      if (label && !phoneLabel.test(label)) continue;

      const before = line.slice(0, index);
      const after = source.slice(previousEnd);
      if (/[\p{L}\p{N}_+]$/u.test(before) || /^[\p{L}\p{N}_]/u.test(after))
        continue;
      if (amountUnit.test(after) || suffixNonPhoneLabel.test(after)) continue;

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
    heading = undefined;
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
