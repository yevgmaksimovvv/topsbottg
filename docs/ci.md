# CI и деплой

Workflow [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) запускается при обновлении PR, при push в `main` и вручную через GitHub Actions. Набор проверок зависит от изменённых файлов. Правила находятся в [`.github/ci-paths.yml`](../.github/ci-paths.yml).

## Какие задачи запускаются

| Изменения | Проверки |
| --- | --- |
| `AGENTS.md`, `.agents/**`, `docs/**`, Markdown вне правил полного CI | Только `changes` и `checks` |
| `frontend/**` | `lint`, `browser`, `package` |
| `src/**` | `lint`, `python`, `postgres`, `package` |
| `src/topsbottg/models.py` | Как `src/**`, плюс `migrations` |
| `migrations/**` | `lint`, `python`, `postgres`, `migrations`, `package` |
| `tests/browser/**` | `lint`, `browser` (для `nginx-csp.mjs` также `package`) |
| `tests/js/**` | `lint` (внутри него запускаются JS-тесты) |
| Обычные Python-тесты | `lint`, `python` |
| `tests/test_postgres*.py` | `lint`, `python`, `postgres` (для `test_postgres_legacy_migrations.py` также `migrations`) |
| Shell-скрипты и шаблоны служб/таймеры systemd в `scripts/**` | `lint`, `python` (для `backup.sh` и `backup-archive.sh` также `postgres`, для `scripts/ci/**` все проверки) |
| `scripts/check_nginx_mime.py` | `lint`, `python`, `package` |
| `nginx/**`, `docker-compose.yml` | `python`, `package` |
| `.env.example` | `python` |
| `Dockerfile`, `.dockerignore` | `package` |
| `.github/**`, файлы зависимостей Python и npm, `scripts/ci/**`, пути вне известных групп | Все проверки |

При изменении нескольких частей наборы объединяются. Например, изменение Python-сервиса запускает PostgreSQL-тесты даже без изменения схемы: поведение транзакций от схемы не зависит.

Сами задачи:

- `lint` — Ruff, `bash -n` для всех отслеживаемых `.sh`, `node --check` для frontend и тесты `tests/js/*.test.mjs`;
- `python` — pytest без тестов с меткой `postgres`, с отчётом покрытия ветвлений;
- `postgres` — pytest с меткой `postgres` на PostgreSQL 16;
- `browser` — Playwright/Chromium и скриншоты Mini App;
- `migrations` — `alembic upgrade head` на новой PostgreSQL 16;
- `package` — `nginx -t`, проверка MIME, защитных и cache-заголовков HTML/CSS/ES-модулей, API и SSE на Nginx 1.27 с локальным upstream, браузерная проверка Mini App под реальной CSP (включая blob-медиа и SSE), сборка Docker-образа.

Задача `changes` определяет набор проверок, а `checks` завершается успешно только тогда, когда все обязательные для изменения задачи прошли. `Skipped` у нерелевантной задачи — нормальный результат. Тесты маршрутизации находятся в `tests/js/ci-paths.test.mjs` и `tests/js/ci-selective.test.mjs`.

При ручном запуске workflow (`workflow_dispatch`) **всегда запускаются все проверки**.

## Когда происходит деплой

Выбор CI suites и решение о production deploy независимы. Успешный `checks` обязателен для релиза, но состав запущенных suites не определяет, требуется ли выкладка.

При push в `main` автоматический deploy разрешён, если хотя бы один изменённый путь попал в группу `deployment` в [`.github/ci-paths.yml`](../.github/ci-paths.yml). Она использует `some-with-excludes`: каждый файл проверяется отдельно, поэтому для смешанного diff достаточно одного пути вне исключений. Неизвестные пути вне исключений также считаются потенциально влияющими на приложение и приводят к полному CI и deploy.

Группа `deployment` исключает `.agents/**`, `AGENTS.md`, `docs/**`, все `**/*.md`, `tests/**`, `.github/**`, `scripts/ci/**`, `.env.example`, `.gitignore`, `LICENSE`, `package.json` и `package-lock.json`. Изменения npm-зависимостей проходят полный CI. Изменения shell-скриптов хоста вне `scripts/ci/**` и файлов systemd включают автоматический CD после успешного `checks`.

PR никогда не деплоится. Ручной `workflow_dispatch` на `main` всегда запускает полный CI и разрешает релиз независимо от path filter; запуск на другой ветке не деплоит.

После пропущенных документационных push `.deployed-sha` может отставать от `main` без изменения runtime. Неудавшийся релиз runtime-изменения не считается доставленным только потому, что следующий документационный push успешно прошёл CI. Для повторной доставки нужен отдельно согласованный `workflow_dispatch` на `main` либо следующий runtime-релиз.

Скрипт сверяет SHA с текущим `origin/main`, делает резервную копию БД и выкладывает конкретную проверенную ревизию. Если `main` успел уйти вперёд, старая выкладка прекращается. Порядок запуска и состав приложения описаны в [README](../README.md).

Успешный `checks` **не означает успешный деплой**: проверяйте результат отдельной задачи `Deploy production`.

## Запуск проверок локально

```bash
uv sync --locked --extra dev
uv run --locked ruff check .
uv run --locked python -m pytest -q -m "not postgres"

npm ci
node --test tests/js/*.test.mjs
npx playwright install chromium
npm run test:browser
```

PostgreSQL-тестам нужна база и `POSTGRES_TEST_URL`:

```bash
POSTGRES_TEST_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/topsbottg \
  uv run --locked python -m pytest -q -m postgres
```

Проверка миграций: `DATABASE_URL=... uv run --locked alembic upgrade head`. Используйте отдельную тестовую базу: эта команда применяет миграции.

## Ограничения проверок

Скриншоты из `browser` сохраняются как artifact на семь дней, но автоматического сравнения с эталоном нет. Отчёт о покрытии Python публикуется без обязательного порога. Прохождение Chromium не заменяет проверку в Telegram WebView на конкретном устройстве.

Для запрета слияния PR с красным CI задайте `checks` как обязательную проверку в правилах защиты `main`. Сам workflow не блокирует ручное слияние на уровне GitHub.

Интеграционные тесты внешнего резервирования находятся в `tests/test_offsite_backup.py`. Python job устанавливает официальный restic 0.20.0 с проверкой SHA-256; тесты используют синтетические архивы в локальных зашифрованных репозиториях restic, включая подключение к отдельному OpenSSH на loopback.
