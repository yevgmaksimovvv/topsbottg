# Локальные резервные копии PostgreSQL

Из корня установленного проекта: `./scripts/backup.sh`. Используется существующий Compose-проект и PostgreSQL 16; файл custom-format создаётся в `backups/` (или `BACKUP_DIR` из окружения/.env, абсолютный либо относительно корня). Каталог 0700, архив 0600. Не размещайте архивы в дереве frontend или общедоступном каталоге. Блокировка общая для ручного, ежедневного и pre-deploy запуска при одинаковом BACKUP_DIR. Lock ждёт до 30 секунд; dump и проверка ограничены по времени (65 и 15 секунд с запасом на завершение). После проверки TOC архив публикуется атомарно. Удаляются только завершённые архивы этого формата старше 30 суток, кроме семи последних; старые SQL-файлы не затрагиваются. Ошибка retention выводится отдельно, созданный архив сохраняется.

Проверка без создания копии: `./scripts/backup.sh --check`. Проверяет новейший завершённый архив (mtime), размер, права 0600, TOC и возраст до 26 часов включительно. Ненулевой код означает проблему; проверка TOC не гарантирует восстановимость всех данных. Регулярно выполняйте пробное восстановление. Локальная копия не защищает от потери VPS.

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
df -h /home/deploy/apps/topsbottg
docker compose ps postgres
``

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

Сверьте версию миграции, количества и связи записей с исходной синтетической БД, включая foreign keys. CI проверяет круговой dump/restore с синтетическими связанными строками в двух отдельных БД тестового Compose-проекта. После проверки удалите только созданный тестовый контейнер и его анонимный volume (`docker rm -fv topsbottg-restore-test`).

Дамп не включает volume chat_staging. При восстановлении после аварии отдельно сохраните/восстановите согласованный набор staged-файлов; до ручной сверки очереди держите отправку остановленной (не запускайте app/worker с production-токеном). Сопоставьте ожидающие отправки с доступными файлами и фактическими результатами Telegram, отсутствующие вложения и неопределённые отправки передайте оператору. Не помечайте их доставленными автоматически и не повторяйте отправку вслепую. Разрешение на запуск worker и перенос данных в production — отдельная операция.
## Зашифрованная внешняя копия

Внешняя копия создаётся `./scripts/backup-offsite.sh`. Скрипт не запускает `pg_dump`: он выбирает самый свежий завершённый `topsbottg-*.dump` и под общим `.backup.lock` создаёт временную hard link в `BACKUP_DIR/.offsite-staging/`. После сверки inode и SHA-256 общий lock освобождается до сетевой передачи: локальный retention может удалить исходное имя, не прерывая копирование. Restic читает закреплённый inode, а hard link очищается при завершении; остатки после аварийного kill удаляются при следующем запуске. Отдельная блокировка внешней операции сериализует загрузку и retention. Проверяются формат имени, размер, права 0600, возраст не более 26 часов и `pg_restore --list` через PostgreSQL 16. Сам внешний скрипт локальные архивы не удаляет.

Для production используется отдельный SFTP-репозиторий restic. Скрипт не выполняет `restic init`: репозиторий должен быть создан вручную после согласования endpoint. Установите `restic`, `openssh-client`, `openssl`, `python3` и стандартные Linux-утилиты (`flock`, `timeout`, `sha256sum`). Конфигурация хранится у пользователя службы в закрытом каталоге:

```bash
config_dir="$HOME/.config/topsbottg/offsite"
# Используйте порт согласованного SFTP endpoint (22 или, например, 2222).
PORT=22
install -d -m 0700 "$config_dir"
umask 077
printf "RESTIC_REPOSITORY='sftp://backup-user@backup.example.net:%s//srv/restic/topsbottg'\n" "$PORT" > "$config_dir/config"
openssl rand -base64 48 > "$config_dir/restic-password"
ssh-keygen -t ed25519 -N '' -f "$config_dir/id_ed25519"
ssh-keyscan -p "$PORT" -H backup.example.net > "$config_dir/known_hosts"
chmod 0600 "$config_dir/config" "$config_dir/restic-password" \
  "$config_dir/id_ed25519" "$config_dir/known_hosts"
```

Замените только пример endpoint после согласования отдельного хранилища. `ssh-keyscan` сам по себе не подтверждает подлинность сервера: до использования сравните fingerprint ключа для того же hostname и порта с независимым доверенным источником. Служба использует `BatchMode=yes` и `StrictHostKeyChecking=yes`, отдельный identity и только указанный `known_hosts`; пароль SSH-интерактивно не запрашивается. Владелец конфигурационного каталога должен совпадать с пользователем systemd-службы (`User=`). Скрипт определяет каталог через `$HOME` этого пользователя; системный unit не переопределяет его.

Однократная инициализация — только вручную после согласования endpoint. Во всех ручных командах `PORT` должен совпадать с портом в `RESTIC_REPOSITORY` и использованным при формировании `known_hosts`:

```bash
set -a
. "$config_dir/config"
set +a
export RESTIC_PASSWORD_FILE="$config_dir/restic-password"
restic -o "sftp.command=ssh -i '$config_dir/id_ed25519' -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile='$config_dir/known_hosts' -o GlobalKnownHostsFile=/dev/null -o IdentitiesOnly=yes -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no -o ServerAliveInterval=60 -o ServerAliveCountMax=5 -p $PORT backup-user@backup.example.net -s sftp" init
```

Храните копию содержимого `restic-password` отдельно от VPS и отдельно от SFTP-доступа. Потеря пароля шифрования делает данные невосстановимыми. Не помещайте конфигурацию, пароль или SSH-ключ в Git, `.env`, unit-файлы или логи.

Каждый snapshot помечается `topsbottg-postgres`. Перед повторной загрузкой скрипт ищет snapshot с тем же путём исходного архива и сравнивает SHA-256 через `restic dump`; изменившийся файл загружается повторно, даже если его размер и mtime не изменились. После подтверждённой загрузки или проверки уже существующего snapshot выполняются отдельные `restic forget` и `restic prune`. Политика — 14 ежедневных, 8 еженедельных и 12 ежемесячных snapshot; backup и forget используют одну группировку по hostname и тегам: retention не зависит от уникального пути локального архива, а фильтр по тегу изолирует snapshot TOPSBOT. Ошибка загрузки или проверки не запускает retention.

Проверка удалённой свежести без загрузки: `./scripts/backup-offsite.sh --check`. Она проверяет самый новый snapshot с тегом `topsbottg-postgres`, требует возраст не более 26 часов и возвращает ненулевой код при отсутствии, устаревании или недоступности репозитория. Systemd-служба выполняет эту проверку после резервирования.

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

Сначала задайте `config_dir` и `PORT` как при инициализации, выберите snapshot с нужной датой, затем восстановите его только в отдельный закрытый каталог:

```bash
set -a
. "$config_dir/config"
set +a
export RESTIC_PASSWORD_FILE="$config_dir/restic-password"
restic -o "sftp.command=ssh -i '$config_dir/id_ed25519' -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile='$config_dir/known_hosts' -o GlobalKnownHostsFile=/dev/null -o IdentitiesOnly=yes -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no -o ServerAliveInterval=60 -o ServerAliveCountMax=5 -p $PORT backup-user@backup.example.net -s sftp" snapshots --tag topsbottg-postgres
restore_dir=/var/tmp/topsbottg-offsite-restore
install -d -m 0700 "$restore_dir"
restic -o "sftp.command=ssh -i '$config_dir/id_ed25519' -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile='$config_dir/known_hosts' -o GlobalKnownHostsFile=/dev/null -o IdentitiesOnly=yes -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no -o ServerAliveInterval=60 -o ServerAliveCountMax=5 -p $PORT backup-user@backup.example.net -s sftp" restore SNAPSHOT_ID --target "$restore_dir"
find "$restore_dir" -type f -name 'topsbottg-*.dump' -print
```

Выберите восстановленный `.dump` и выполните описанную выше процедуру пробного восстановления #54 в пустую изолированную PostgreSQL 16. Не восстанавливайте поверх production. Дамп не включает `chat_staging`; до ручной сверки очереди отправка должна оставаться остановленной. Перенос данных и запуск worker в production — отдельная операция.
