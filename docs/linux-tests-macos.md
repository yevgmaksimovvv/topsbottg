# Linux-проверки на macOS

Запускайте проверки резервирования и выкладки в отдельной Linux VM с Docker, например в отдельном профиле Colima. Тесты запускают временные Compose-проекты с синтетическими данными. Для обычного локального прогона и полного набора CI используйте [команды CI](ci.md#запуск-проверок-локально).

## Подготовка

Выполните на Mac из корня репозитория. Используйте профиль, выделенный под тесты. Параметр `--activate=false` сохраняет выбранный контекст Docker. Для диагностики с Mac указывайте `--context` явно. [Colima](https://github.com/abiosoft/colima/discussions/954)

```bash
colima start --profile topsbotqa --runtime docker --activate=false
env -u DOCKER_HOST -u DOCKER_CONTEXT docker --context colima-topsbotqa version
```

Внутри VM нужны Bash, Git, curl, tar, GNU `timeout`, `flock`, `ss`, локаль `C.UTF-8`, Docker Engine, Compose v2 и uv. На Ubuntu недостающие `timeout`, `flock` и `ss` предоставляют пакеты `coreutils`, `util-linux` и `iproute2`. Установите недостающие утилиты **в VM** и проверьте, что они доступны в `/usr/local/bin:/usr/bin:/bin`. Для uv используйте [инструкцию установки](https://docs.astral.sh/uv/getting-started/installation/).

Python 3.12 и PostgreSQL 16 соответствуют [CI](../.github/workflows/ci.yml). Если в VM нет Python 3.12, uv может загрузить его при синхронизации. Версии пакетов берутся из `uv.lock`. Для Chromium дополнительно нужны Node.js 22, `npm ci` и [установка браузера](ci.md#запуск-проверок-локально). Запускайте Chromium с `LANG=C.UTF-8`, чтобы проверять кириллические имена скачиваемых файлов. [Синхронизация uv](https://docs.astral.sh/uv/concepts/projects/sync/)

## Репетиция backup/restore и deploy

Сохраните блок в отдельный файл и запустите через `bash` из корня репозитория на Mac. Скрипт передаёт в VM архив `HEAD` без незакоммиченных файлов и запускает команды с пустым окружением и отдельным каталогом для конфигурации инструментов. Тесты самостоятельно создают синтетическую конфигурацию.

```bash
set -euo pipefail

profile=topsbotqa
sha=$(git rev-parse --verify HEAD)
runner=$(cat <<'LINUX'
set -euo pipefail

for tool in bash git tar uv curl flock timeout ss locale docker; do
  command -v "$tool" >/dev/null || { echo "Missing Linux tool: $tool" >&2; exit 1; }
done
test "$(uname -s)" = Linux
test "$(locale charmap)" = UTF-8 || { echo "C.UTF-8 unavailable in Linux" >&2; exit 1; }
uname -srmo
uv --version

umask 077
qa_dir=$(mktemp -d /tmp/topsbot-linuxqa.XXXXXXXX)
trap 'rm -rf -- "$qa_dir"' EXIT
mkdir "$qa_dir/src" "$qa_dir/home"
tar -xf - -C "$qa_dir/src"
cd "$qa_dir/src"
test ! -e .env && test ! -e .git && test ! -e .venv || exit 1

export HOME="$qa_dir/home"
export XDG_CACHE_HOME="$HOME/.cache"
export DOCKER_HOST=unix:///var/run/docker.sock
export GIT_CONFIG_NOSYSTEM=1
docker version --format '{{.Server.Version}}'
docker compose version
docker compose up --help | grep -q -- '--wait-timeout' || exit 1
docker compose config --help | grep -q -- '--hash' || exit 1
uv sync --locked --extra dev --python 3.12
uv run --locked python --version
printf 'Git archive SHA %s\n' "$1"

# The restore test uses this setting only as an opt-in switch.
POSTGRES_TEST_URL=postgresql+asyncpg://backup_test@127.0.0.1:1/source_db \
  uv run --locked python -m pytest -q -rs tests/test_backup_script.py tests/test_postgres_backup_restore.py

exec 9>/tmp/topsbot-linuxqa-port18080.lock
flock -w 600 9 || { echo "Timed out waiting for the Linux deploy lock" >&2; exit 1; }
require_port() {
  local listeners
  listeners=$(ss -H -ltn 'sport = :18080') || return 1
  test -z "$listeners" || { echo "Linux port 18080 is occupied" >&2; return 1; }
}
require_port
TOPSBOT_BLUEGREEN_TEST=1 uv run --locked python -m pytest -q -rs tests/test_bluegreen_deploy.py
require_port
TOPSBOT_DEPLOY_COMPOSE_TEST=1 uv run --locked python -m pytest -q -rs tests/test_deploy_compose.py
require_port
LINUX
)
git archive "$sha" |
  colima ssh --profile "$profile" -- /usr/bin/env -i PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 bash -c "$runner" _ "$sha"
```

- `test_backup_script.py` проверяет скрипт резервирования с заглушкой Docker и реальными Linux-утилитами. `test_postgres_backup_restore.py` создаёт свою PostgreSQL 16, восстанавливает дамп в другую БД и сравнивает схему и данные. В этой команде `POSTGRES_TEST_URL` служит только переключателем restore-теста. Для полного набора `-m postgres` задайте [URL отдельной тестовой БД](ci.md#запуск-проверок-локально).
- `test_bluegreen_deploy.py` и `test_deploy_compose.py` включают сценарии с реальными Docker, PostgreSQL и Nginx и тестовым транспортом вместо Telegram. Оба используют один порт `127.0.0.1:18080` внутри VM. Запускайте их последовательно, под той же блокировкой во всех сеансах профиля. При занятом порте дождитесь окончания другого прогона или используйте собственный профиль.
- Для каждой команды сохраните SHA, итоговую строку pytest с числами `passed` и `skipped` и код выхода. `-rs` показывает причины пропусков. Пропущенный сценарий восстановления или выкладки перепроверьте с его переменной включения.

## Диагностика и завершение

- `Missing Linux tool` указывает утилиту, которую нужно установить в VM. Если Docker Engine или Compose недоступны, проверьте профили Colima, версию Compose и доступ к сокету внутри VM. При отсутствии `up --wait-timeout` или `config --hash` обновите Compose в тестовом профиле. Убедитесь, что реестр образов и источник Python-пакетов доступны из VM.
- При отказе `uv sync --locked` сверьте Python 3.12 и соответствие `pyproject.toml` и `uv.lock` выбранному SHA. Повторите из чистого архива после исправления окружения. Сохраняйте исходный lockfile и параметры проверки. Для ошибок локали проверьте `locale charmap` в VM и исключите переопределение `LANG` через `LC_ALL`.
- Скрипт удаляет временный каталог. Тесты останавливают свои Compose-проекты. После прерывания дождитесь штатной очистки. Если остались контейнеры, проверьте метки `com.docker.compose.project` и `com.docker.compose.project.working_dir` и останавливайте только контейнеры своего прогона по точным ID в этом профиле. Используйте `docker --context colima-topsbotqa` с Mac. Тома выкладки могут остаться после `compose down`. Для удаления сначала подтвердите принадлежность точного тома тестовому проекту по метке. Избегайте `docker system prune` и общей очистки томов. [Область Compose-проекта](https://docs.docker.com/compose/how-tos/project-name/), [поведение compose down](https://docs.docker.com/reference/cli/docker/compose/down/)
