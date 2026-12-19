# Эксплуатация production

## HTTP, TLS и продление

Хостовый Nginx принимает HTTP на `80` и завершает TLS на `127.0.0.1:8443` с `ssl proxy_protocol`. Участок между публичным `443` и этим адресом требует уточнения у оператора. Хостовый Nginx проксирует приложение на `http://127.0.0.1:18080`. Контейнерный Nginx обслуживает HTTP, раздаёт Mini App и проксирует API и SSE к `app:8000`.

Хостовый Nginx читает `fullchain.pem` из Docker-тома `certbot_etc`. Для проверки HTTP-01 контейнер раздаёт `/.well-known/acme-challenge/` из тома `certbot_www`. Сохраните оба тома, профиль `certbot` и обработку ACME при обновлениях.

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

На VPS используйте установленный checkout и существующий Compose-проект с его `.env`.

```bash
cd /home/deploy/apps/topsbottg
git rev-parse HEAD
cat .deployed-sha
docker compose ps
docker compose exec -T nginx nginx -t
curl -fsS --max-time 10 http://127.0.0.1:18080/healthz
systemctl list-timers --all topsbot-cert-renew.timer certbot.timer
systemctl show topsbot-cert-renew.service -p Result -p ExecMainStatus
```

Сверьте доставленный SHA и `Deploy production` по [правилам CI/CD](ci.md#когда-происходит-деплой). При проверке релиза повторите внешний HTTPS и проверьте заголовки Mini App, MIME статических файлов и работу SSE в тестовом сеансе. Для согласованной диагностики хостового прокси оператор с нужными правами проверяет `sudo nginx -t` и актуальный TLS listener.

## Запуск и восстановление

Штатная выкладка проходит через [CI/CD](ci.md). При согласованном ручном запуске на подготовленном VPS проверьте имя Compose-проекта, DNS, хостовый Nginx, TLS, `.env`, сохранённые тома и свежую [резервную копию](backups.md). Сначала должен стать доступен `postgres`, затем `app` применяет миграции и запускает API, бота и worker. После успешной проверки `app` стартует контейнерный Nginx. Для согласованного запуска с сохранёнными контейнерами используйте `docker compose up -d --no-recreate --wait postgres app nginx`, затем проверьте локальный и публичный `/healthz`. Для первоначального развёртывания требуется отдельно подготовить хостовый прокси, сертификат и DNS.

При частичной выкладке следуйте [процедуре возобновления](ci.md#возобновление-выкладки-и-хранение-релизов). При потере данных остановите отправку, выберите пригодный архив и сначала восстановите его в [изолированную PostgreSQL 16](backups.md#пробное-восстановление). Дамп PostgreSQL не включает `chat_staging`. До согласованного запуска worker сверяйте очередь с сохранёнными файлами и результатами доставки. Внешняя копия опциональна. При потере VPS восстановление зависит от доступных вне него копий и конфигурации хостового прокси.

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
