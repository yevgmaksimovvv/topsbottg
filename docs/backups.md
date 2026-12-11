# Локальные резервные копии PostgreSQL

Из корня установленного проекта: `./scripts/backup.sh`. Используется существующий Compose-проект и PostgreSQL 16; файл custom-format создаётся в `backups/` (или `BACKUP_DIR` из окружения/.env, абсолютный либо относительно корня). Каталог 0700, архив 0600. Не размещайте архивы в дереве frontend или общедоступном каталоге. Блокировка общая для ручного, ежедневного и pre-deploy запуска при одинаковом BACKUP_DIR. Lock ждёт до 30 секунд; dump и проверка ограничены по времени (65 и 15 секунд с запасом на завершение). После проверки TOC архив публикуется атомарно. Удаляются только завершённые архивы этого формата старше 30 суток, кроме семи последних; старые SQL-файлы не затрагиваются. Ошибка retention выводится отдельно, созданный архив сохраняется.

Проверка без создания копии: `./scripts/backup.sh --check`. Проверяет новейший завершённый архив (mtime), размер, права 0600, TOC и возраст до 26 часов включительно. Ненулевой код означает проблему; проверка TOC не гарантирует восстановимость всех данных. Регулярно выполняйте пробное восстановление. Локальная копия не защищает от потери VPS.

## Ручная установка timer

Только после разрешения владельца. Подставьте реального непривилегированного пользователя deploy с уже настроенным доступом к Compose и абсолютный путь к установленному checkout. Проверьте доступ к .env и каталогу backup; не добавляйте пароли в unit. Например, для deploy и /home/deploy/apps/topsbottg:

```bash
cd /home/deploy/apps/topsbottg
sed -e 's|@DEPLOY_USER@|deploy|g' \
    -e 's|@PROJECT_DIR@|/home/deploy/apps/topsbottg|g' \
    scripts/topsbottg-backup.service.in | sudo tee /etc/systemd/system/topsbottg-backup.service >/dev/null
sudo install -m 0644 scripts/topsbottg-backup.timer /etc/systemd/system/topsbottg-backup.timer
sudo systemctl daemon-reload
sudo systemctl start topsbottg-backup.service
sudo systemctl enable --now topsbottg-backup.timer
systemctl list-timers --all topsbottg-backup.timer
sudo journalctl -u topsbottg-backup.service --no-pager -n 50
sudo -u deploy /home/deploy/apps/topsbottg/scripts/backup.sh --check
```

Расписание — ежедневно в 03:00 UTC; Persistent=true восполняет пропущенный запуск. Отключение: `sudo systemctl disable --now topsbottg-backup.timer`. CI/CD не устанавливает unit и не включает timer.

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
