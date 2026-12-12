---
name: topsbot-ci
description: "GitHub Actions TOPSBOT: диагностика красного CI, выборочные проверки, повторное ревью после исправления и подтверждение статуса CD. Использовать при падении PR checks и проверке готовности PR."
license: Apache-2.0
---

# Диагностика CI

Адаптировано из openai/skills: gh-fix-ci. Изменено для GitHub-коннектора, текущего workflow и раздельных полномочий разработчика/ревьюера. См. LICENSE.txt и NOTICE.txt.

1. Определить PR и точный head SHA. Через GitHub-коннектор получить workflow runs, jobs, результаты checks и job logs. Если локальный gh доступен и разрешён, можно использовать gh pr checks <PR>, gh run view <run-id> --log-failed и gh run view <run-id> --json headSha,status,conclusion,jobs. Не искать токены и не менять авторизацию ради доступа.
2. Сверить SHA, event и попытку запуска. Прочитать .github/ci-paths.yml, .github/workflows/ci.yml, docs/ci.md и scripts/ci/check-results.mjs. Определить какие suites обязаны выполняться для diff, а какие могут быть skipped.
3. Извлечь минимальный релевантный фрагмент ошибки с удалением секретов и персональных данных. Найти первопричину, отделить дефект приложения, ошибку теста, инфраструктуру и flaky timing. Ссылка на run/job обязательна, если доступна.
4. Воспроизвести локально точную команду и соответствующее окружение: Python 3.12/uv locked, Node 22/npm ci, PostgreSQL 16, закреплённый Playwright. Для ошибок CI gate проверить тесты ci-paths и ci-selective. Не ослаблять assertions, не отключать нужные suites и не повышать timeout без установленной причины.
5. Разработчик с поручением исправить PR правит тот же PR и повторяет затронутые тесты; архитектор формирует задачу, ревьюер фиксирует замечание, но не подменяет разработчика. Не требовать нового подтверждения на каждое исправление в уже порученной области.
6. После обновления PR проверить новый SHA и новые checks. Перезапускать только нужную проверку PR при доказанном временном сбое и если операция разрешена. Не перезапускать main/deploy и не вызывать workflow_dispatch на main для диагностики.
7. Отдельно проверить CD при оценке релиза: успешный checks не означает, что Deploy production выполнен. Не путать skipped, running и success. Изменение AGENTS.md по-прежнему запускает полный CI, но не автоматический CD; AGENTS.md и .agents/** исключены из группы deployment. Ручной workflow_dispatch на main — явный полный CI и релиз. Успешный CI последующего документационного push не означает доставку ранее неудавшегося runtime-релиза; сверять отдельный Deploy production и .deployed-sha.

Результат: проверенный SHA, ошибочный job, причина, изменение/необходимая задача, реально выполненные проверки, итоговый статус. Если логи недоступны, не выдумывать их.

## Справка

- https://docs.github.com/en/actions/monitoring-and-troubleshooting-workflows/monitoring-workflows/using-workflow-run-logs
- https://docs.github.com/en/actions/using-workflows/re-running-workflows-and-jobs
