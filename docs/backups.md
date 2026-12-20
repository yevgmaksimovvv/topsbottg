# Локальные резервные копии PostgreSQL

Из корня установленного проекта: `./scripts/backup.sh`. Используется существующий Compose-проект и PostgreSQL 16; файл custom-format создаётся в `backups/` (или `BACKUP_DIR` из окружения/.env, абсолютный либо относительно корня). Каталог 0700, архив 0600. Не размещайте архивы в дереве frontend или общедоступном каталоге. Блокировка общая для ручного, ежедневного и pre-deploy запуска при одинаковом BACKUP_DIR. Lock ждёт до 30 секунд; dump и проверка ограничены по времени (65 и 15 секунд с запасом на завершение). После проверки TOC архив публикуется атомарно. Удаляются только завершённые архивы этого формата старше 30 суток, кроме семи последних; старые SQL-файлы не затрагиваются. Ошибка retention выводится отдельно, созданный архив сохраняется.

Из [каталога production](production.md#подключение-и-диагностика) выполните `./scripts/backup.sh --check`. Команда проверяет новейший завершённый архив (mtime), размер, права 0600, TOC и возраст до 26 часов включительно. Ненулевой код означает проблему. Проверяйте восстановимость пробным восстановлением. При потере VPS локальные копии также могут быть потеряны. Внешнее резервирование подключается по отдельному решению владельца.

## Systemd: резервирование и контроль свежести

Установка и изменение расписания выполняются только после разрешения владельца. Используйте непривилегированного пользователя `deploy` с уже настроенным доступом к Compose и абсолютный путь к установленному checkout. Проверьте доступ к .env и каталогу backup; не добавляйте пароли в unit. Пример для `/home/deploy/apps/topsbottg`:

```bash
cd /home/deploy/apps/topsbottg
sed -e 's|@DEPLOY_USER@|deploy|g' \
    -e 's|@PROJECT_DIR@|/home/deploy/apps/topsbottg|g' \
    scripts/topsbottg-backup.service.in | sudo tee /etc/systemd/system/topsbottg-backup.service >/dev/null
sudo install -m 0644 scripts/topsbottg-backup.timer /etc/systemd/system/topsbottg-backup.timer
sed -e 's|@DEPLOY_USER@|deploy|g' \
    -e 's|@PROJECT_DIR@|/home/deploy/apps/topsbottg|g' \
    scripts/topsbottg-backup-check.service.in | sudo tee /etc/systemd/system/topsbottg-backup-check.service >/dev/null
sudo install -m 0644 scripts/topsbottg-backup-check.timer /etc/systemd/system/topsbottg-backup-check.timer
sudo systemd-analyze verify \
    /etc/systemd/system/topsbottg-backup.service \
    /etc/systemd/system/topsbottg-backup.timer \
    /etc/systemd/system/topsbottg-backup-check.service \
    /etc/systemd/system/topsbottg-backup-check.timer
sudo systemctl daemon-reload
sudo systemctl start topsbottg-backup.service
sudo systemctl enable --now topsbottg-backup.timer topsbottg-backup-check.timer
systemctl list-timers --all 'topsbottg-backup*'
sudo systemctl status topsbottg-backup.timer topsbottg-backup-check.timer --no-pager
sudo journalctl -u topsbottg-backup.service --no-pager -n 50
sudo -u deploy /home/deploy/apps/topsbottg/scripts/backup.sh --check
```

Backup timer запускает создание копии ежедневно в 03:00 UTC. Отдельный freshness-check timer запускает read-only `backup.sh --check` каждый час в :15 UTC. Оба используют `Persistent=true`, поэтому systemd восполняет пропущенный запуск. Check service работает от `deploy`, не получает привилегий и не изменяет архивы. Возраст последней пригодной копии должен быть не более 26 часов.

При ненулевом результате проверки сначала проверьте состояние обоих backup units, свободное место и доступность PostgreSQL:

```bash
systemctl status topsbottg-backup.timer topsbottg-backup.service --no-pager
systemctl status topsbottg-backup-check.timer topsbottg-backup-check.service --no-pager
journalctl -u topsbottg-backup.service -u topsbottg-backup-check.service --no-pager -n 100
cd /home/deploy/apps/topsbottg
df -h .
docker compose ps postgres
```

После устранения причины выполните `sudo systemctl start topsbottg-backup.service`, затем `sudo systemctl start topsbottg-backup-check.service` и убедитесь в успешном exit status и `Backup status: ok`. Не удаляйте старые копии и не объявляйте проблему устранённой до успешной проверки. Локальный systemd journal — канал наблюдения; внешний alert этой конфигурацией не создаётся.

Для отключения расписаний: `sudo systemctl disable --now topsbottg-backup.timer topsbottg-backup-check.timer`. CI/CD не устанавливает unit и не включает timer.

## Пробное восстановление

Никогда не восстанавливайте поверх production. Используйте отдельную пустую PostgreSQL 16 без сети, с синтетическими данными для регулярных тестов, без токена Telegram и запуска приложения/worker. Архив должен оставаться доступен только оператору. Пример для локального Docker (имя контейнера должно быть свободным):

```bash
archive=/absolute/path/to/test.dump
docker run -d --name topsbottg-restore-test --network none \
  -e POSTGRES_USER=restore_test -e POSTGRES_DB=restore_test \
  -e POSTGRES_HOST_AUTH_METHOD=trust postgres:16
# Дождитесь готовности (команда должна вернуть accepting connections):
docker exec topsbottg-restore-test pg_isready -U restore_test -d restore_test
docker exec -i topsbottg-restore-test pg_restore --exit-on-error --no-owner --no-acl \
  -U restore_test -d restore_test < "$archive"
docker exec topsbottg-restore-test psql -X -v ON_ERROR_STOP=1 -U restore_test -d restore_test \
  -c 'SELECT version_num FROM alembic_version;'
```

Сверьте версию миграции, количества и связи записей с исходной синтетической БД, включая foreign keys. CI проверяет круговой dump/restore с синтетическими связанными строками и отдельно репетирует восстановление очереди вложений. После проверки удалите только созданный тестовый контейнер и его анонимный volume (`docker rm -fv topsbottg-restore-test`).

### Репетиция восстановления очереди вложений

В Linux с локальным Docker Compose из чистого checkout выполните:

```bash
uv sync --locked --extra dev
POSTGRES_TEST_URL=enabled uv run --locked python -m pytest -q -rs -s \
  tests/test_postgres_backup_restore.py
```

Здесь `POSTGRES_TEST_URL` включает тесты этого файла. Оба теста поднимают собственные временные Compose-проекты PostgreSQL 16 без сети и опубликованных портов. Репетиция применяет текущие миграции Alembic к пустой исходной БД, создаёт синтетические записи, выполняет штатный `backup.sh` и восстанавливает архив в новую БД. Из отдельной копии staging исключён один файл. При двух проходах read-only сверки должны совпасть все записи пользователей, диалогов, сообщений, вложений и очереди с исходной БД. В выводе ожидаются шесть сценариев и `0 sends`. Приложение, polling и worker в стенде отсутствуют.

### Сверка очереди перед разрешением на запуск

1. Сохраните исходный дамп и снимок staging отдельно, сверив время и происхождение обеих копий. Сопоставьте версию Alembic с выбранной ревизией приложения. Держите изолированную восстановленную БД недоступной всем экземплярам приложения. В совмещённом режиме отправку ведёт `app`, в Blue-Green — `worker`. Оставьте также остановленным `polling` и закройте запись через веб-слоты, чтобы очередь и staging оставались неподвижными. Флаги чата исходящие отправки не блокируют.
2. Зафиксируйте интервал от создания снимка до полной остановки старых отправителей. Сопоставьте задания и результаты за этот интервал с доступными подтверждениями у оператора. Даже запись `queued` с нулём попыток в старом снимке могла быть отправлена после снимка. Отсутствие результата в базе само по себе не подтверждает отсутствие доставки.
3. Восстановите согласованный том `chat_staging` или его копию. Для каждого незавершённого вложения сверьте `staging_key` (48 строчных шестнадцатеричных символов) с именем обычного файла в корне `CHAT_STAGING_DIR`. Проверьте читаемость пользователем роли, размер по `chat_attachments.size` и происхождение из согласованной копии. Символьная ссылка, неверный размер или неподтверждённое происхождение требуют ручной сверки. Конечный успешный результат подтверждайте также по идентификаторам сообщения и файла. Пользуйтесь только локальным выводом следующих диагностических запросов.

```sql
BEGIN READ ONLY;
SET LOCAL statement_timeout = '15s';
SELECT version_num FROM alembic_version;
SELECT o.id, o.status, o.attempts, o.retry_at, o.claimed_until, o.error_code,
       m.kind, a.staging_key, a.size,
       (o.telegram_message_id > 0 AND o.telegram_message_id = m.telegram_message_id
        AND m.conversation_id = o.conversation_id AND m.telegram_chat_id = u.telegram_id
        AND (m.kind = 'text' OR (a.available AND a.telegram_file_id IS NOT NULL))) IS TRUE
         AS recorded_delivery,
       o.reply_to_message_id, parent.direction AS reply_direction,
       parent_outbox.status AS reply_outbox_status,
       CASE
         WHEN o.reply_to_message_id IS NULL THEN 'none'
         WHEN parent.id IS NULL THEN 'missing'
         WHEN parent.conversation_id <> o.conversation_id OR m.conversation_id <> o.conversation_id
           THEN 'different_conversation'
         WHEN (parent.telegram_message_id > 0 AND parent.telegram_chat_id = u.telegram_id
               AND (parent.direction = 'incoming'
                    OR (parent_outbox.status = 'sent'
                        AND parent_outbox.conversation_id = parent.conversation_id
                        AND parent_outbox.telegram_message_id = parent.telegram_message_id))) IS TRUE
           THEN 'recorded'
         ELSE 'unconfirmed'
       END AS reply_target
FROM chat_message_outbox AS o
JOIN chat_messages AS m ON m.id = o.message_id
JOIN conversations AS c ON c.id = o.conversation_id
JOIN users AS u ON u.id = c.user_id
LEFT JOIN chat_attachments AS a ON a.chat_message_id = m.id
LEFT JOIN chat_messages AS parent ON parent.id = o.reply_to_message_id
LEFT JOIN chat_message_outbox AS parent_outbox ON parent_outbox.message_id = parent.id
WHERE o.status IN ('queued', 'sending') OR o.updated_at >= :'snapshot_from'::timestamptz
ORDER BY o.id;
ROLLBACK;
```

Передайте SQL-блок на стандартный ввод локальной команды `psql -X -v ON_ERROR_STOP=1 -v snapshot_from="$snapshot_from" -f -`, подключённой к изолированной копии. В `snapshot_from` укажите время начала снимка в UTC. Запрос включает родительское сообщение ответа независимо от его возраста. `reply_target=recorded` означает, что исходящее задание и родитель связаны с одним диалогом и у родителя есть достаточные для ответа Telegram-идентификаторы. Проверьте остальные значения вручную до допуска зависимого ответа. Для связанных кампаний сверяйте `status` и `error_code` в `campaign_recipients` с `chat_message_outbox` по `outbox_id`. Статус для истории и повтора берётся [из очереди](campaign-api.md#статус-доставки). При расхождении сохраните обе записи и внесите задание в список спорных. Если запрос не завершился в лимит, остановитесь и согласуйте ограниченные диапазоны ключей один раз, с консолидированным итогом.

| Наблюдение | Ручное решение |
| --- | --- |
| `queued`, файл доступен | Сохраните запись и файл. Допуск возможен после сверки внешнего результата, целостности и состояния сообщения, на которое отвечает задание. |
| `queued`, файла нет | Заблокируйте запуск, найдите согласованную копию. Если восстановление невозможно, оператор отдельно согласует закрытие задания с сохранением сообщения и истории. |
| `sending`, захват ещё действует или истёк | Зафиксируйте состояние на момент сверки. Истечение разрешает worker повторно захватить задание, но не показывает, дошло ли оно до Telegram. Сверьте результат вручную до запуска. |
| Исход неизвестен | Зафиксируйте отдельное решение для задания. Сюда относятся неизвестный результат после таймаута, потери сети или подтверждения, а также противоречивые записи. Истечение `retry_at` и повторная сверка по тому же снимку сами по себе ничего не меняют. |
| `sent` с согласованным подтверждением | Сохраните сообщение, метаданные доставки и состояние очереди. Успешная доставка вложения может не иметь локального staging-файла. |
| `failed` с подтверждённым окончательным отказом | Сохраните историю отказа. Причину и любые последующие действия согласуйте с оператором. Терминальный статус без достаточного подтверждения относится к неизвестному исходу. |

[PostgreSQL 16 — pg_restore](https://www.postgresql.org/docs/16/app-pgrestore.html) · [PostgreSQL 16 — режим read-only](https://www.postgresql.org/docs/16/sql-set-transaction.html) · [Telegram Bot API — результат отправки документа](https://core.telegram.org/bots/api#senddocument).

**Точка остановки.** Пока есть спорное задание, держите всю отправку остановленной. Сохраните исходные строки и файлы, а спорные идентификаторы заведите в закрытый список оператора с причиной, проверенным фактом и решением. Это список для ручной сверки: текущий worker о нём не знает. Простое ожидание, удаление файлов, массовый сброс очереди или изменение статусов по результатам одного запроса не изолируют задания безопасно. Для последующего запуска требуется явное решение владельца по каждому спорному заданию, включая зависимые ответы и записи кампаний, и отдельное согласование любых точечных изменений.

Дамп охватывает БД. Вне него восстановите согласованный staging с владельцем и правами, ревизию приложения и образы, защищённые параметры окружения (`.env`, параметры PostgreSQL и `DATABASE_URL`, токен бота, роли администраторов, домен, URL Mini App, лимиты и флаги чата). Проверьте имя Compose-проекта, DNS, хостовый и контейнерный Nginx, TLS, systemd-расписание backup и путь к архивам. Для Blue-Green сверьте маршрут, снимок веб-слота и ревизии фоновых ролей по [порядку восстановления выкладки](ci.md#blue-green-для-api-и-mini-app). Восстанавливайте доступы из согласованного защищённого источника.

**Допуск.** Владелец подтверждает закрытие списка спорных записей, соответствие схемы, файлов и окружения, отсутствие параллельных отправителей и принимает отдельное решение о включении. После согласованного старта сверяйте количество и возраст заданий и прогресс обработки. Повторный застой или противоречие возвращает процесс к остановке и ручной сверке. Для журнала репетиции сохраняйте UTC, SHA, версию PostgreSQL и Alembic, численность очереди по сценариям и результаты проверок. Токены, тексты, реальные идентификаторы и файлы в журнал не включайте.

## Зашифрованная внешняя копия

Внешняя копия создаётся `./scripts/backup-offsite.sh`. Скрипт выбирает последний завершённый `topsbottg-*.dump` по mtime и проверяет формат имени, режим 0600 и `pg_restore --list` через PostgreSQL 16. Возраст 26 часов отсчитывается от UTC в имени архива. Имя фиксирует начало `pg_dump`, поэтому mtime должна отставать от UTC в имени максимум на 120 секунд и не может быть в будущем.

Под общим `.backup.lock` скрипт закрепляет inode временной жёсткой ссылкой в `BACKUP_DIR/.offsite-staging/` и сверяет SHA-256. После этого локальный retention может удалить исходное имя, пока restic читает закреплённый inode. Ссылка удаляется при завершении, остатки после принудительной остановки очищаются при следующем запуске. Сам внешний скрипт локальные архивы не удаляет. Отдельная блокировка сериализует внешние операции, включая проверку и retention.

Используйте [restic 0.20.0](https://github.com/restic/restic/releases/tag/v0.20.0), OpenSSH, Python 3 и стандартные Linux-утилиты. Для нового согласованного SFTP endpoint подготовьте каталог от имени пользователя службы:

```bash
config_dir="$HOME/.config/topsbottg/offsite"
sftp_host=backup.example.net
sftp_user=backup-user
sftp_port=2222
install -d -m 0700 "$config_dir"
umask 077
cat > "$config_dir/config" <<'EOF'
RESTIC_REPOSITORY='sftp:topsbottg-offsite:/srv/restic/topsbottg'
EOF
cat > "$config_dir/ssh_config" <<EOF
Host topsbottg-offsite
    HostName $sftp_host
    User $sftp_user
    Port $sftp_port
    IdentityFile "$config_dir/id_ed25519"
    UserKnownHostsFile "$config_dir/known_hosts"
    GlobalKnownHostsFile /dev/null
    BatchMode yes
    StrictHostKeyChecking yes
    IdentitiesOnly yes
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    ConnectTimeout 15
    ServerAliveInterval 60
    ServerAliveCountMax 5
EOF
openssl rand -base64 48 > "$config_dir/restic-password"
ssh-keygen -t ed25519 -N '' -f "$config_dir/id_ed25519"
ssh-keyscan -p "$sftp_port" -H "$sftp_host" > "$config_dir/known_hosts"
chmod 0600 "$config_dir"/{config,ssh_config,restic-password,id_ed25519,known_hosts}
```

До подключения сравните отпечаток ключа в `known_hosts` с доверенным источником для согласованных hostname и порта. Установите открытый ключ на стороне SFTP. Владельцем каталога и закрытых файлов должен быть пользователь `User=` службы. Параметр SSH `-F` изолирует конфигурацию подключения от обычных пользовательских и системных настроек.

Для ранее настроенного репозитория оператор один раз переносит hostname, порт и пользователя из прежнего URL в `ssh_config`, затем заменяет URL в `config` на `sftp:topsbottg-offsite:/абсолютный/путь`. Сохраните тот же путь, пароль restic, ключ SSH и проверенный `known_hosts`. Для уже инициализированного репозитория пропустите генерацию ключей и пароля и команду `init`. Скрипт не мигрирует конфигурацию и снимки автоматически.

В отдельном сеансе оператора определите команду для ручных операций. Инициализируйте только новый репозиторий после согласования endpoint:

```bash
config_dir="$HOME/.config/topsbottg/offsite"
. "$config_dir/config"
export RESTIC_REPOSITORY RESTIC_PASSWORD_FILE="$config_dir/restic-password"
offsite_restic() { restic -o "$(printf '"sftp.args=-F ""%s/ssh_config"""' "$config_dir")" "$@"; }
offsite_restic init
```

Храните пароль restic отдельно от VPS и SFTP-доступа. Потеря пароля делает данные невосстановимыми. Не помещайте конфигурацию, пароль или SSH-ключ в Git, `.env`, unit-файлы или логи.

Restic записывает UTC из имени источника в `--time` и создаёт snapshot с тегом `topsbottg-postgres-pending`. После чтения через `restic dump` и сверки SHA-256 скрипт заменяет pending на теги `topsbottg-postgres` и `topsbottg-postgres-verified` и проверяет итоговую запись. Метка SHA-256 связывает повтор с точным путём и содержимым. Повтор дочитывает pending без новой копии, а после изменения байтов загружает новый snapshot даже при прежних размере и mtime.

`./scripts/backup-offsite.sh --check` отсчитывает 26 часов от UTC в каноническом имени пути и сверяет его с временем самого snapshot. Systemd выполняет эту проверку после резервирования. Pending и старые снимки с одним тегом `topsbottg-postgres` не участвуют в проверке. Старые снимки оставляются в репозитории до отдельной инвентаризации и проверки SHA-256 оператором.

После подтверждения выполняются `restic forget` и `restic prune`. Политика хранения по hostname для проверенных снимков — 14 ежедневных, 8 еженедельных и 12 ежемесячных. При ротации сохраняется копия с текущей SHA-256, даже когда календарный слот занят. После `prune` скрипт подтверждает наличие этой копии по ID. Pending и legacy остаются при retention. Периодичность `prune` сохранена. Синтетический прогон проверяет работоспособность, а решение о частоте `prune` требует замеров времени операции и объёма освобождаемого места на согласованном репозитории.

### Ручная установка systemd timer

Установка и включение выполняются отдельно, только после разрешения владельца. Сначала настройте конфигурационный каталог для пользователя deploy, затем подставьте пользователя и абсолютный путь к checkout:

```bash
cd /home/deploy/apps/topsbottg
sed -e 's|@DEPLOY_USER@|deploy|g' \
    -e 's|@PROJECT_DIR@|/home/deploy/apps/topsbottg|g' \
    scripts/topsbottg-backup-offsite.service.in \
  | sudo tee /etc/systemd/system/topsbottg-backup-offsite.service >/dev/null
sudo install -m 0644 scripts/topsbottg-backup-offsite.timer \
  /etc/systemd/system/topsbottg-backup-offsite.timer
sudo systemctl daemon-reload
sudo systemctl start topsbottg-backup-offsite.service
sudo systemctl enable --now topsbottg-backup-offsite.timer
systemctl list-timers --all topsbottg-backup-offsite.timer
sudo journalctl -u topsbottg-backup-offsite.service --no-pager -n 50
sudo -H -u deploy /home/deploy/apps/topsbottg/scripts/backup-offsite.sh --check
```

Локальный timer из предыдущего раздела запускается в 03:00 UTC, внешний — в 03:30 UTC. Внешний запуск не зависит от deploy; свежесть и пригодность локального архива проверяются перед чтением. `Persistent=true` восполняет пропущенный запуск. CI/CD не устанавливает и не включает timer. Отключение: `sudo systemctl disable --now topsbottg-backup-offsite.timer`.

### Восстановление внешнего snapshot

В отдельном сеансе оператора определите `offsite_restic`, как при инициализации. Выберите проверенный snapshot и восстановите его в закрытый каталог:

```bash
offsite_restic snapshots --tag topsbottg-postgres,topsbottg-postgres-verified
restore_dir="$(mktemp -d)"
offsite_restic restore SNAPSHOT_ID --target "$restore_dir"
find "$restore_dir" -type f -name 'topsbottg-*.dump' -exec sha256sum -- {} +
```

Сверьте полученную SHA-256 со значением в теге `topsbottg-sha256-…` выбранного snapshot.

Выберите восстановленный `.dump` и выполните [пробное восстановление](#пробное-восстановление) в пустую изолированную PostgreSQL 16.
