---
name: topsbot-postgres
description: "Разработка и ревью FastAPI, SQLAlchemy async, PostgreSQL 16, Alembic и транзакционной бизнес-логики TOPSBOT. Использовать для API, выплат, запросов, моделей, конкурентных операций и миграций."
license: MIT
---

# API и целостность данных

## Перед изменениями

Проследить маршрут в api.py, chat_api.py, campaign_api.py или attachment_api.py, схемы в schemas.py, авторизацию в access.py/security.py и фактическую операцию хранения в services.py, conversations.py, campaigns.py или chat_outbox.py. Проверить models.py, историю migrations/versions/ и соответствующие тесты.

- Определить предусловия операции, допустимые состояния и результат. Различать отсутствие ресурса, отсутствие доступа, некорректный запрос и конфликт.
- Проверять права на сервере; валидировать вход через существующие схемы. Не доверять клиентским ID и производным полям. Согласованно изменять все вызывающие компоненты и контракт.
- Использовать существующие async session factory и границы транзакций. Один AsyncSession на конкурентную задачу; не делить его между asyncio.gather. Не вводить собственный второй слой ORM.
- Действия, меняющие один инвариант, выполнять в одной транзакции; откатывать частичные изменения. Уникальность обеспечивать ограничением базы, а не только предварительным SELECT. Проверять конфликт повторного idempotency key по каноническому payload.
- Для конкурентных изменений читать уже существующие блокировки и их порядок. Не менять их произвольно. SELECT FOR UPDATE / SKIP LOCKED применять по назначению; SKIP LOCKED годится для захвата очереди, но не для точного пользовательского списка. Проверить повторное чтение при конфликте, stale snapshot, rollback и deadlock.
- Не выполнять необратимую отправку Telegram как часть новой произвольной SQL-транзакции; соблюдать уже согласованный протокол claim/settle, а для выплат учитывать существующие payout_send_lock и отмену. События SSE публиковать только после commit.
- Не менять автоматически платёжные статусы в переписке/кампаниях. Не выводить необработанные реквизиты в обычные ответы и логи.

## Миграции

Новая ревизия от актуального Alembic head; применённые миграции неизменны. Проверить ограничения, индексы, backfill существующих строк и порядок добавления NOT NULL/unique. Проверить upgrade head на пустой PostgreSQL 16 и переход с предыдущей схемы с синтетическими данными. Не запускать миграции на реальной БД.

## Проверки

- uv run --locked ruff check .
- uv run --locked python -m pytest -q -m "not postgres"
- POSTGRES_TEST_URL указывает на отдельную тестовую PostgreSQL 16; uv run --locked python -m pytest -q -m postgres.
- Для миграций DATABASE_URL указывает на отдельную тестовую БД; uv run --locked alembic upgrade head.
- Конкуренция: независимые сессии, синхронизация барьерами, проверка фактических строк после commit/rollback. Не использовать реальные данные или сетевые вызовы Telegram.
- Проверить количество SQL-запросов и планы на репрезентативной тестовой базе, если задача затрагивает большие списки; не запускать тяжёлый EXPLAIN ANALYZE на production.

## Справка

- https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html
- https://www.postgresql.org/docs/16/sql-select.html
- https://www.postgresql.org/docs/16/transaction-iso.html
- https://alembic.sqlalchemy.org/en/latest/tutorial.html
- https://fastapi.tiangolo.com/tutorial/testing/
