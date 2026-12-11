# Подтверждение адресатов кампании

POST `/api/admin/message-campaigns/preview` принимает `user_ids` и `study_group_ids`, возвращает `recipient_count`, `recipients` и `recipient_set_sha256`. Digest — SHA-256 в lowercase hex от UTF-8 JSON-массива уникальных внутренних ID пользователей, отсортированных численно, без пробелов (например, `[1,2,10]` или `[]`).

POST `/api/admin/message-campaigns` принимает те же критерии, `text`, `recipient_set_sha256` и заголовок `Idempotency-Key`. Новая кампания требует валидный digest из подтверждённого preview. Отсутствие/неверный формат или подтверждённый пустой состав — 422. Несовпадение актуального состава — 409 с `detail="campaign_recipient_set_changed"`; транзакция откатывается. После обновления preview необходимо новое явное подтверждение и новый ключ.

Повтор ранее успешного запроса возвращает прежнюю кампанию по ключу, fingerprint критериев и текста и digest сохранённого снимка, независимо от изменения групп. Legacy replay без digest допускается только для совпадающего прежнего payload. Другой fingerprint или digest — 409 idempotency conflict. При сетевой ошибке повторяют неизменённый исходный запрос с тем же ключом и digest.
