# Эксплуатация production

## HTTP, TLS и продление

Хостовый Nginx принимает HTTP на `80` и завершает TLS на `127.0.0.1:8443` с `ssl proxy_protocol`. Внешний HTTPS проходит через этот listener. Какой процесс принимает публичный `443` и передаёт соединение на `8443`, нужно уточнить у оператора. Хостовый Nginx проксирует HTTP на `127.0.0.1:18080`.

В текущем production на `18080` отвечает `edge`. Он раздаёт версию Mini App из активного маршрута и проксирует `/healthz`, API и SSE к `web-blue:8000` или `web-green:8000`. Telegram polling и обработка очереди работают в отдельных сервисах `polling` и `worker`. В совмещённом режиме тот же порт занимает контейнерный `nginx`, а запросы к бэкенду идут в `app:8000`.

Хостовый Nginx читает `fullchain.pem` из Docker-тома `certbot_etc`. Для проверки HTTP-01 `edge` или `nginx` раздаёт `/.well-known/acme-challenge/` из тома `certbot_www`. Сохраните оба тома, профиль `certbot`, обработку ACME и защитные заголовки Mini App и API при обновлениях.

Хостовый `topsbot-cert-renew.timer` вызывает `/usr/local/sbin/topsbot-cert-renew` в `03:00` и `15:00` по времени VPS со случайной задержкой до 30 минут. На хосте также активен `certbot.timer`. Перед изменением расписания оператору нужно сверить области ответственности обоих таймеров. Содержимое обёртки и root crontab через `deploy` недоступно.

Исторические `scripts/prod-bootstrap.sh`, `scripts/issue-letsencrypt-cert.sh`, `scripts/renew-letsencrypt-cert.sh` и `scripts/generate-local-certs.sh` сохранены до согласования миграции. Не используйте их для запуска текущего production. Выпуск ожидает Compose Nginx на `127.0.0.1:80`, хотя он опубликован на `18080`. Продление в скрипте перезагружает контейнерный Nginx, а сертификат загружает хостовый. Генератор записывает самоподписанный сертификат в общий том. `LETSENCRYPT_EMAIL` относится к историческому выпуску.

## Подключение и диагностика

Подставьте согласованный SSH-адрес VPS и публичный домен из `APP_DOMAIN`. Домен должен совпадать с хостом в `MINI_APP_URL`. С рабочей машины проверьте DNS и HTTPS с обычной валидацией сертификата.

```bash
domain=bot.example.com
dig +short "$domain" A
dig +short "$domain" AAAA
curl -fsS --max-time 10 "https://$domain/healthz"
curl -fsSI --max-time 10 "https://$domain/miniapp/"
ssh deploy@vps.example.com
```

На VPS используйте установленный checkout. Возьмите имя действующего Compose-проекта из метки `com.docker.compose.project` его работающего `postgres` и подставьте его в `project`. Сверьте работу контейнеров, порт и метки ревизий.

```bash
cd /home/deploy/apps/topsbottg
git rev-parse HEAD
cat .deployed-sha
project=имя_действующего_проекта
docker ps --filter "label=com.docker.compose.project=$project" \
  --format '{{.ID}} {{.Label "com.docker.compose.service"}} {{.Status}} {{.Ports}} {{.Label "org.opencontainers.image.revision"}}'
curl -fsS --max-time 10 http://127.0.0.1:18080/healthz
systemctl list-timers --all topsbot-cert-renew.timer certbot.timer
systemctl show topsbot-cert-renew.service -p Result -p ExecMainStatus
```

Сверьте маркер режима с работающими контейнерами и ответом на `18080`.

- **Blue-Green.** `.deploy/bluegreen.enabled` — обычный файл без символьной ссылки со значением `enabled`. `edge` слушает `127.0.0.1:18080`, работают активный веб-слот и по одному `polling` и `worker`. Контейнеры `app` и `nginx` должны быть остановлены. Подставьте в `edge_id` ID работающего `edge` из списка выше. Первый запрос покажет обслуживаемый слот и SHA Mini App. Сверьте их с конфигурацией соответствующего релиза и метками веб-слота и фоновых ролей. Их SHA могут различаться после выкладки только интерфейса.

  ```bash
  docker exec "$edge_id" wget -qO- http://127.0.0.1:8089/
  docker exec "$edge_id" nginx -t -c /srv/top/current.conf
  ```

- **Совмещённый режим.** `.deploy/bluegreen.enabled` и `.deploy/bluegreen/current.conf` отсутствуют, `nginx` слушает `127.0.0.1:18080`, работает `app`, отдельных ролей в работе нет. Подставьте ID работающего `nginx` в `nginx_id` и выполните `docker exec "$nginx_id" nginx -t`.
- **Неопределённое состояние.** При расхождении признаков, недоступном маршруте или наличии `.deploy-in-progress` ограничьтесь диагностикой. Сохраните маркеры, контейнеры, каталоги релизов и журнал `.deploy-failures.log`. Согласуйте восстановление по [порядку возобновления](ci.md#возобновление-выкладки-и-хранение-релизов) и [инструкции Blue-Green](ci.md#первый-переход-и-возврат).

Сверьте доставленный SHA и `Deploy production` по [правилам CI/CD](ci.md#когда-происходит-деплой). При проверке релиза повторите внешний HTTPS и проверьте заголовки Mini App, MIME статических файлов и работу SSE в тестовом сеансе. Для согласованной диагностики хостового прокси оператор с нужными правами проверяет `sudo nginx -t` и актуальный TLS listener.

## Запуск и восстановление

Штатная выкладка проходит через [CI/CD](ci.md). **В Blue-Green и при неопределённом состоянии не запускайте `app` или `nginx`, в том числе через `docker compose up` с базовым Compose-файлом или через `docker start`.** Совмещённый `app` применяет миграции и запускает API, polling и worker, а `nginx` занимает тот же `18080`, что и `edge`. Не запускайте весь набор сервисов одной командой и не меняйте маркеры вручную для обхода проверок. Используйте [порядок восстановления и согласованного возврата](ci.md#первый-переход-и-возврат).

При подтверждённом совмещённом режиме используйте штатную [процедуру возобновления выкладки](ci.md#возобновление-выкладки-и-хранение-релизов). Перед согласованным запуском проверьте имя Compose-проекта, DNS, хостовый Nginx, TLS, `.env`, сохранённые тома и свежую [резервную копию](backups.md). Для первоначального развёртывания отдельно подготовьте хостовый прокси, сертификат и DNS.

При потере данных остановите отправку, выберите пригодный архив и сначала восстановите его в [изолированную PostgreSQL 16](backups.md#пробное-восстановление). Дамп PostgreSQL не включает `chat_staging`. До согласованного запуска worker сверяйте очередь с сохранёнными файлами и результатами доставки. Внешняя копия опциональна. При потере VPS восстановление зависит от доступных вне него копий и конфигурации хостового прокси.

## Ручной доступ к Adminer

Штатная выкладка не пересоздаёт Adminer. После неё проверьте, что старый контейнер не работает с публикацией `0.0.0.0:8080` или `[::]:8080`.

```bash
docker compose --profile adminer ps --all adminer
docker ps --filter publish=8080 --format '{{.Names}} {{.Ports}}'
```

Существующий контейнер может сохранять старую привязку даже в остановленном состоянии. Не запускайте его через `docker start`, эта команда повторно применит старую привязку. Для согласованного ручного доступа дождитесь готовности PostgreSQL и пересоздайте только Adminer из обновлённого Compose в установленном проекте.

```bash
docker compose up -d --no-deps --force-recreate adminer
docker compose port adminer 8080
```

Ожидаемая привязка на VPS — `127.0.0.1:8080`. При любой другой привязке остановите Adminer. После проверки с рабочей машины откройте туннель и перейдите на `http://127.0.0.1:8080`.

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8080:127.0.0.1:8080 deploy@vps.example.com
```

По окончании закройте туннель и выполните `docker compose stop adminer` на VPS. [Профили Compose](https://docs.docker.com/compose/how-tos/profiles/), [публикация портов Docker](https://docs.docker.com/engine/network/port-publishing/).
