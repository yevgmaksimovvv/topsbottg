# Приложение. Зашифрованная внешняя копия

Подключайте внешнее хранилище только по отдельному решению владельца. Исходный архив создаётся по [инструкции локального резервирования](backups.md) и имеет те же [границы дампа](backups.md#границы-дампа).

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

[Локальный timer](backups.md#systemd-резервирование-и-контроль-свежести) запускается в 03:00 UTC, внешний — в 03:30 UTC. Внешний запуск не зависит от deploy; свежесть и пригодность локального архива проверяются перед чтением. `Persistent=true` восполняет пропущенный запуск. CI/CD не устанавливает и не включает timer. Отключение: `sudo systemctl disable --now topsbottg-backup-offsite.timer`.

### Восстановление внешнего snapshot

В отдельном сеансе оператора определите `offsite_restic`, как при инициализации. Выберите проверенный snapshot и восстановите его в закрытый каталог:

```bash
offsite_restic snapshots --tag topsbottg-postgres,topsbottg-postgres-verified
restore_dir="$(mktemp -d)"
offsite_restic restore SNAPSHOT_ID --target "$restore_dir"
find "$restore_dir" -type f -name 'topsbottg-*.dump' -exec sha256sum -- {} +
```

Сверьте полученную SHA-256 со значением в теге `topsbottg-sha256-…` выбранного snapshot.

Выберите восстановленный `.dump` и выполните [пробное восстановление](backups.md#пробное-восстановление) в пустую изолированную PostgreSQL 16.
