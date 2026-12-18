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
| Shell-скрипты и шаблоны служб/таймеры systemd в `scripts/**` | `lint`, `python` (для `backup.sh` также `postgres`, для `scripts/ci/**` все проверки) |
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

Под блокировкой скрипт сверяет SHA с `origin/main` до резервного копирования и повторяет проверку после сборки, перед заменой контейнеров. PostgreSQL должен быть готов, а резервная копия должна пройти существующую проверку. Порядок запуска и состав приложения описаны в [README](../README.md).

Успешный `checks` **не означает успешный деплой**: проверяйте результат отдельной задачи `Deploy production`.

## Возобновление выкладки и хранение релизов

`.deploy-in-progress` фиксирует SHA перед заменой app. App и nginx получают метку `org.opencontainers.image.revision`. Скрипт проверяет метки проекта и ревизии, источники bind mounts, здоровье app, Alembic и HTTP через nginx. Только после этих проверок он обновляет checkout и `.deployed-sha`. При частичном отказе журнал `.deploy-failures.log` хранит фазу, код и доступный статус контейнеров, включая их фактические ревизии. Журнал ограничен примерно 9 КиБ и доступен владельцу. Следующий согласованный запуск проверяет состояние и продолжает выкладку актуального `main` с одной копией app. Откат приложения и PostgreSQL выполняется отдельной ручной операцией.

После успеха сохраняются текущий и предыдущий успешный релизы и все каталоги, на которые указывают mounts или Compose-метки контейнеров проекта, включая остановленные контейнеры. Для очистки подходят только чистые зарегистрированные detached worktrees с совпадающими именем и SHA. При неизвестной предыдущей ревизии или неподтверждённых ссылках выводится предупреждение. Размер build cache можно посмотреть на хосте командой `docker system df`; очистка этого cache в релизный скрипт не входит.

Скрипт сверяет хеш конфигурации работающего PostgreSQL с результатом `docker compose config --hash postgres` для целевого релиза. При изменении объявленных томов или сетей он также сверяет подключения PostgreSQL и параметры соответствующих Docker-ресурсов. Изменения configs, secrets и параметров PostgreSQL, которые Compose исключает из хеша и скрипт не может подтвердить через Docker, блокируют обычную выкладку. Несовпадение или недоступность проверок требует отдельной согласованной операции.

Согласованное изменение томов или сетей PostgreSQL выполняют по точному целевому SHA в отдельном checkout, с именем действующего Compose-проекта и его `.env`. Перед операцией нужна проверенная резервная копия. После неё проверьте доступность и данные PostgreSQL, сохранив установленный checkout и маркеры выкладки на последнем успешном релизе. Затем запустите обычную выкладку актуального `main`. Она проверит реально подключённые ресурсы до замены app и nginx. Скрипт автоматически PostgreSQL не пересоздаёт.

Если хеш не сходится, проверьте версию Compose в метке `com.docker.compose.version` существующего контейнера и сравните с `docker compose version`. Просматривайте полные результаты Compose и inspect только в закрытой сессии, поскольку они могут содержать пароли. Неоднозначные определения или расхождение параметров по-прежнему блокируют выкладку.

Интеграционный тест с реальными Docker Compose, PostgreSQL и Nginx запускается на отдельном Linux Docker-хосте со свободным локальным портом 18080. Используются синтетические данные и заглушка приложения без Telegram. Тест проверяет восстановление после частичной выкладки и восстановление тестовой строки из pre-deploy дампа.

```bash
TOPSBOT_DEPLOY_COMPOSE_TEST=1 uv run --locked python -m pytest -q tests/test_deploy_compose.py
```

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

Интеграционные тесты внешнего резервирования находятся в `tests/test_offsite_backup.py`. Python job устанавливает официальный restic 0.20.0 с проверкой SHA-256; тесты используют только синтетический архив и локальный зашифрованный restic-репозиторий, не production endpoint и не пользовательские данные.
