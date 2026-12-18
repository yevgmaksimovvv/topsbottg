import assert from "node:assert/strict";
import { test } from "node:test";

import {
  extractPaymentPhone,
  extractPaymentSnapshotPhone,
  paymentSnapshotText,
} from "../../frontend/js/payment-details.js";

test("payment snapshot retains the text and legacy display format", () => {
  const raw = "  Банк · + 7 (911) 00-7-38 93\nИмя: Тест  ";
  assert.equal(paymentSnapshotText(raw), raw);
  assert.equal(paymentSnapshotText({ raw_payment_details: raw, phone: "other" }), raw);
  assert.equal(paymentSnapshotText({ raw_payment_details: "", phone: "other" }), "");
  assert.equal(paymentSnapshotText(null), "");
  const legacy = { phone: "9110073893", bank_name: "Тест", empty: "", unset: null };
  assert.equal(paymentSnapshotText(legacy), "phone: 9110073893\nbank_name: Тест");
  assert.deepEqual(extractPaymentSnapshotPhone(legacy), {
    status: "unique",
    phone: "+79110073893",
  });
});

test("legacy fields other than phone are display-only and raw text takes precedence", () => {
  const unknown = {
    metadata: "+79110000001",
    reply: "тел. +79110000001",
    telegram_id: "79110000001",
    recipient_full_name: "Тест\nphone: 9110000001",
  };
  assert.match(paymentSnapshotText(unknown), /metadata: \+79110000001/);
  assert.deepEqual(extractPaymentSnapshotPhone(unknown), { status: "missing" });
  assert.deepEqual(extractPaymentSnapshotPhone({ ...unknown, phone: "9110073893" }), {
    status: "unique",
    phone: "+79110073893",
  });
  assert.deepEqual(extractPaymentSnapshotPhone({
    phone: "9110000001",
    raw_payment_details: "ФИО: Тест, тел. 9110073893",
  }), {
    status: "unique",
    phone: "+79110073893",
  });
});

test("Russian phone formats normalize and deduplicate by number", () => {
  const samples = [
    "+ 7 (911) 00-7-38 93",
    "8 (911) 007-38-93",
    "79110073893",
    "9110073893",
    "7.9...1 100 (73) 893",
    "+\u00a0  7\t(911)\u202f00\u20147\u201338\u221293",
    "Тестовый банк · + 7 (911) 00-7-38 93\nПолучатель: Тест Тестов",
    "8 (911) 007-38-93, + 7 (911) 00-7-38 93\n9110073893",
    "Карта: 0000 0000 0000 0000, тел.: 9110073893",
    "9110073893 доб. 123",
    "9110073893 ext. 9110000001",
  ];
  for (const text of samples) {
    assert.deepEqual(extractPaymentPhone(text), {
      status: "unique",
      phone: "+79110073893",
    }, text);
  }
  assert.deepEqual(extractPaymentPhone("+7 (495) 000-00-00"), {
    status: "unique",
    phone: "+74950000000",
  });
});

test("two distinct phones are ambiguous", () => {
  for (const text of [
    "9110073893\n+ 7 (911) 000-00-01",
    "9110073893, 89110000001",
    "+79110073893 +79110000001",
  ]) {
    assert.deepEqual(extractPaymentPhone(text), { status: "ambiguous" }, text);
  }
});

test("filled fields never carry their label over to a following phone", () => {
  for (const prefix of [
    "ФИО: Тест Тестов",
    "ФИО Тест Тестов",
    "Тестовый банк · ФИО: Тест Тестов",
    "Тестовый банк; ФИО: Тест Тестов",
    "ИНН: не указан",
    "ИНН организации: формируется",
    "bank_name: Тестовый банк",
  ]) {
    assert.deepEqual(extractPaymentPhone(`${prefix}\n+79110073893`), {
      status: "unique",
      phone: "+79110073893",
    }, prefix);
    assert.deepEqual(
      extractPaymentPhone(`${prefix}\n+79110073893\n+79110000001`),
      { status: "ambiguous" },
      prefix,
    );
  }
});

test("payment field labels apply to the neighboring fragment only", () => {
  for (const text of [
    "9110073893 — ИНН, +79110000001",
    "9110073893 ИНН; +79110000001",
    "9110073893 (ИНН) | +79110000001",
    "ИНН: 9110073893, +79110000001",
    "ИНН\n9110073893, +79110000001",
    "ИНН получателя:\n9110073893, +79110000001",
    "ИНН (10 цифр): 9110073893; +79110000001",
    "Сумма, руб.: 9110073893 | +79110000001",
    "9110073893 (ИНН организации), +79110000001",
    "ИНН\n\n9110073893\n+79110000001",
  ]) {
    assert.deepEqual(extractPaymentPhone(text), {
      status: "unique",
      phone: "+79110000001",
    }, text);
  }
  assert.deepEqual(
    extractPaymentPhone("Моб. +79110073893, карта 0000 0000 0000 0000, +79110000001"),
    { status: "ambiguous" },
  );
});

test("non-phone, partial and unsupported fragments do not yield a number", () => {
  const samples = [
    "",
    "банк и имя",
    "91100",
    "8110073893",
    "+8 (911) 007-38-93",
    "+44 911 007 38 93",
    "+1 9110073893",
    "0000091100738930",
    "0000 0911 0073 8930",
    "0000000091100738930",
    "0000 0000 9110 0738 930",
    "0000 0000 0911 0073 8930",
    "00000000091100738930",
    "12345 9110073893",
    "9110073893-12",
    "91100\n73893",
    "91100\u202873893",
    "91100абв73893",
    "abc9110073893",
    "9110073893abc",
    "١9110073893",
    "Номер карты 9110073893",
    "счёт: + 7 (911) 00-7-38 93",
    "ИНН: 9110073893",
    "ИНН\n9110073893",
    "ИНН получателя:\n9110073893",
    "ИНН получателя\n9110073893",
    "ИНН организации\n9110073893",
    "ИНН (10 цифр):\n9110073893",
    "Сумма, руб.:\n9110073893",
    "ФИО:\n9110073893",
    "ИНН (10 цифр): 9110073893",
    "Данные (ИНН организации): 9110073893",
    "Сумма, руб.: 9110073893",
    "9110073893 (ИНН организации)",
    "9110073893 — ИНН",
    "9110073893 — ИНН +79110000001",
    "ИНН:\n9110073893",
    "ИНН:\r\n9110073893",
    "Сумма 9110073893",
    "9110073893 (сумма)",
    "9110073893 ₽",
    "telegram_user_id: 9110073893",
    "recipient_full_name: 9110073893",
    "reply: 9110073893",
    "card_number: 9110073893",
  ];
  for (const text of samples)
    assert.deepEqual(extractPaymentPhone(text), { status: "missing" }, text);
});
