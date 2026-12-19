---
name: topsbot-telegram-delivery
description: "Telegram Bot API, aiogram FSM, регистрация и реквизиты, личные диалоги, текстовые кампании, outbox, вложения и повтор доставки TOPSBOT. Использовать при изменениях обработчиков, worker и хранилища сообщений."
license: MIT
---

# Бот, FSM и доставка

## Обработчики

Прочитать `bot.py`, `fsm_storage.py`, `main.py` и тесты. При изменении маршрутизации сверить команды, callback, активное FSM-состояние, тип чата, регистрацию и обычный текст или медиа. Для свободного ввода проверять признак доверия после нового `/start`, в том числе при повторном update и нажатии старой кнопки.

При изменении FSM проверить создание, переход, очистку и перезапуск dispatcher с PostgreSQL. Проверить зарегистрированного, незарегистрированного, прежнее MemoryStorage, старую кнопку и новый /start, а также все сочетания CHAT_INBOX_ENABLED/CHAT_ENTRYPOINT_ENABLED. Не добавлять второй polling и не использовать настоящий Bot Token в тестах.

## Очередь

1. Проследить создание ChatMessage/ChatMessageOutbox либо payout recipient, claim, внешний вызов и settlement. Проверить поведение при повторной доставке одного update и одного API-запроса.
2. Сохранять существующую атомарность, uniqueness, lease и идентификацию конкретной попытки. Не держать новые блокировки во время сетевого ожидания без доказанной необходимости. Проверить stale lease и конкурирующий worker на PostgreSQL.
3. Различать отказ Telegram, 429 с retry_after, временный сетевой сбой и неизвестный результат после фактической отправки. Не обещать exactly-once; не добавлять автоматический повтор неизвестного результата без явного решения в Issue. Успешная доставка не должна повторяться при штатном retry-failed.
4. Для кампаний проверить дедупликацию и неизменяемый снимок получателей, idempotency key и критерии подтверждения согласно актуальному API. Не менять state выбора выплат. Для SSE использовать идентификаторы после commit, не текст или реквизиты.
5. Для вложений проверить `attachment_api.py`, `attachments.py` и `attachment_staging.py`. `POST /api/admin/conversations/{id}/attachments` принимает фото, документы и OGG/Opus voice с `Idempotency-Key`. Лимит документа и голосового файла 20 000 000 байт, лимит загрузки фото 10 MiB, в Nginx `client_max_body_size 21m` с запасом на multipart. Квота staging — 256 MiB и 1024 файла, при исчерпании API отвечает 507. Очистка пропускает файлы заданий `queued/sending`, удаляет обработанные и удаляет файлы без записи в БД после 24 часов. Проверить MIME, безопасное имя, обрыв загрузки и отсутствие Telegram file URL или токена в ответе.

## Тесты

Использовать существующие fake Telegram sessions и Dispatcher.feed_update, тесты test_bot.py, test_postgres_chat_rollout.py, test_chat_outbox.py и test_postgres_* по теме. Проверять реальные записи БД, очереди, независимые read-маркеры, повтор, отказ доступа, отмену и отсутствие реквизитов в истории/логах. Никаких реальных рассылок, токенов, файлов или пользовательских данных.

## Справка

- https://docs.aiogram.dev/en/latest/dispatcher/finite_state_machine/index.html
- https://core.telegram.org/bots/api
- https://core.telegram.org/bots/webapps
