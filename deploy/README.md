# Выкатка

Что здесь лежит:

| Файл | Что это |
|---|---|
| `nginx.conf` | внутренний nginx контейнера `web`: отдаёт собранный фронт и проксирует `/api` |
| `proxy/outreach.conf` | обратный прокси **хоста**: два поддомена и один сертификат на оба проекта |
| `backup.cron` | ночной бэкап базы с копией в хранилище вне машины |
| `healthwatch.cron` | сторож здоровья раз в пять минут: контейнеры и свежесть бэкапа, тревоги в Telegram |

Боевые отличия компоуза — в `docker-compose.prod.yml`: лимиты памяти
и процессора, журналы в системном журнале машины (переживают выкатку),
фронт только на петле.

## Подготовка машины (один раз)

```bash
# Docker с плагином compose, nginx, certbot, htpasswd
sudo apt install -y docker.io docker-compose-v2 nginx certbot python3-certbot-nginx apache2-utils
# Фаервол: наружу только ssh, 80 и 443
sudo ufw allow OpenSSH && sudo ufw allow 'Nginx Full' && sudo ufw enable
# Каталог бэкапов
sudo mkdir -p /srv/backups/outreach-donors
```

DNS: A-запись `outreach.ДОМЕН` на адрес машины — до шага 5, иначе
certbot не выпустит сертификат.

## Порядок первой выкатки

```bash
# 1. Код и настройки
git clone https://github.com/AnthonyPriceOne2691/outreach-donors-open /srv/outreach-donors
cd /srv/outreach-donors
cp .env.example .env && $EDITOR .env
#    обязательно: POSTGRES_PASSWORD (openssl rand -hex 24),
#    ACCESS_JWT_SECRET (openssl rand -hex 32), BACKEND_IMAGE и WEB_IMAGE
#    (раскомментировать — иначе компоуз соберёт образ на машине),
#    ключи Ahrefs, выдачи и модели. Почту — не сейчас, см. ниже.
#    Желательно сразу: POSTGRES_APP_PASSWORD (openssl rand -hex 24) — сервисы
#    пойдут в базу ролью без суперправ (раздел «Роль приложения в базе»), и
#    AUTH_TOTP_KEY — ключ входа с кодом (раздел «Вход с кодом»).
#    Ключ Hunter (CONTACTS_HUNTER_API_KEY) платный поиск адресов доноров и
#    рекламодателей не включает: его включает только CONTACTS_PAID_SEARCH_ENABLED=true,
#    по умолчанию выключен (решение 12.10.2026) — ключ и учётка Hunter общие с продажами;
#    поиски считаются отдельно от проверок, квоту поисков делят доноры, рекламодатели
#    и сбор базы продаж.

# 2. Образы из реестра, а не сборка на машине
docker compose -f docker-compose.yml -f docker-compose.prod.yml pull

# 3. Подъём: миграции идут одноразовым контейнером до остальных
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d

# 4. Первый админ
docker compose exec api outreach user-add --email ivan@site-sample.com --role admin

# 5. Прокси хоста, пароль на оболочку и сертификат
sudo htpasswd -c /etc/nginx/outreach.htpasswd команда
sudo cp deploy/proxy/outreach.conf /etc/nginx/sites-available/outreach
sudo sed -i 's/outreach.ПРИМЕР.ru/outreach.ДОМЕН/' /etc/nginx/sites-available/outreach
sudo ln -s /etc/nginx/sites-available/outreach /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d outreach.ДОМЕН

# 6. Кроны хоста: бэкап и сторож здоровья. Хранилище и бот — раздел
#    «Копия вне машины и тревоги»; без них оба работают и говорят об этом вслух.
sudo cp deploy/backup.cron /etc/cron.d/outreach-donors-backup
sudo cp deploy/healthwatch.cron /etc/cron.d/outreach-donors-healthwatch
```

**Образы задаются в `.env`, а не `export`.** Раньше инструкция ставила
их командой в шаге 2 — в новом шелле при обновлении их уже не было,
и `up -d` начинал сборку на машине.

**Периметр — два слоя.** Весь сервис — экран, схема API и сам API — закрыт
паролем прокси, данные — ещё и входом сервиса; вход ограничен по частоте
и на прокси, и в сервере. Пропуск сервиса идёт заголовком `X-Access-Token`,
а `Authorization` несёт пароль прокси (с 11.10.2026; до того `/api/` был без
него). Без пароля прокси открыты только вебхуки почты и страница отписки —
у них своя защита (`docs/SECURITY.md`, `tests/test_deploy_proxy.py`).

**Проверка после подъёма:**

```bash
curl -so /dev/null -w '%{http_code}\n' https://outreach.ДОМЕН/api/health # 401 — пароль прокси и на API
curl -so /dev/null -w '%{http_code}\n' -X POST https://outreach.ДОМЕН/api/events/delivery  # 403 — без пароля прокси, отказ подписи
curl -so /dev/null -w '%{http_code}\n' https://outreach.ДОМЕН/            # 401 — пароль прокси
curl -so /dev/null -w '%{http_code}\n' https://outreach.ДОМЕН/api/docs    # 401; с паролем прокси — 404: схемы в бою нет
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps        # все (healthy), кроме migrate
```

**Здоровье фоновых процессов.** У каждого долгоживущего контейнера своя
проверка: воркер — по своей отметке в очереди, циклы добивок и разбора —
по отметкам о жизни на каждом круге, web — по ответу nginx. `unhealthy`
значит «процесс жив, но работу не делает» (завис или падает на каждом
проходе); причину называет `docker inspect --format '{{json .State.Health}}' <контейнер>`.
⚠ Докер `unhealthy` сам НЕ перезапускает — `docker compose restart <сервис>`
делает человек, посмотрев причину. Узнаёт он об этом из тревоги: сторож
(`scripts/healthwatch.sh`, крон раз в пять минут) пишет в Telegram, когда
сервис сломался и когда восстановился, — по переходу, а не каждые пять минут.
Выкатка тревоги не даёт: созданный и ещё не запущенный контейнер (`created`,
пока идут миграции) — поломка, только если стоит так дольше 15 минут
(`HEALTHWATCH_CREATED_GRACE_MIN`).

## Подключение почты (на боевой машине, когда готовы домены)

До этого сервис работает целиком: прогоны, отбор, контакты, очередь
писем. Экран писем говорит, чего не хватает для отправки, и ничего
не уходит наружу. Код для подключения не меняется — только DNS, `.env`
и кабинет платформы.

**Каждый домен отправки подключается сам по себе.** Письмо с ящика
`anna@mail-a.example` подписано `mail-a.example`, несёт `Message-ID`
на `mail-a.example` и просит отвечать на `anna+метка@replies.mail-a.example`.
Общего домена для ответов нет намеренно: он связал бы все домены между
собой — упала его репутация, упали все (`docs/OUTREACH_THREADS.md`).
Поэтому шаги 1, 3, 4 и 6 повторяются для каждого домена.

**Inbound Parse есть только на тарифе Pro.** Всё остальное — DNS,
Domain Authentication, вебхук событий, пробные письма себе (шаг 6) —
делается на любом тарифе, в том числе на пробном, и делать это стоит
заранее. Письма донорам — только после Pro: без Inbound Parse ответы
принимать нечем, и ответ донора пропадёт.

1. **DNS каждого домена отправки** (пример — `mail-a.example`):
   - три CNAME из Domain Authentication в кабинете SendGrid (с включённой
     automated security) — подпись DKIM и SPF ведёт платформа;
   - TXT `_dmarc.mail-a.example` со значением `v=DMARC1; p=none;` — на
     старт: сначала смотрим, что проходит, ужесточаем потом;
   - MX `replies.mail-a.example` → `mx.sendgrid.net`, приоритет 10 — сюда
     приходят ответы доноров.
2. **`.env`:**
   - `OUTREACH_SENDGRID_API_KEY` — ключ с правом Mail Send;
   - `OUTREACH_SENDER_NAME` — имя в подписи письма;
   - `OUTREACH_UNSUBSCRIBE_URL=https://outreach.ДОМЕН/api/unsubscribe`;
   - `OUTREACH_INBOUND_SECRET` — `openssl rand -hex 32`;
   - `OUTREACH_REPLY_SUBDOMAIN` — приставка поддомена ответов, по умолчанию
     `replies`; менять, только если MX из шага 1 заведён под другим именем;
   - `OUTREACH_EVENTS_PUBLIC_KEY` — из кабинета, после включения подписи событий;
   - `OUTREACH_ALLOWED_RECIPIENTS` — **свои ящики**, до конца проверки (шаг 6);
   - последним — `OUTREACH_TRANSPORT=sendgrid`.
3. **Кабинет SendGrid:**
   - Inbound Parse — на каждый `replies.<домен>`, адрес
     `https://inbound:СЕКРЕТ@outreach.ДОМЕН/api/inbound/replies` (секрет
     паролем в адресе: своих заголовков платформа не шлёт). Режим
     разобранный: галку «POST the raw, full MIME message» не ставить;
   - Event Webhook на `https://outreach.ДОМЕН/api/events/delivery`,
     с подписью (Signed Event Webhook), события: Processed, Deferred,
     Delivered, Bounced, Dropped, Spam Reports. `processed` и `deferred`
     не для счёта: по ним решается исход письма, на котором оборвалась связь
     с платформой (`okf/sender-health.md`) — без них такое письмо ждёт
     доставки, отказа или решения человека на экране писем;
   - Tracking → Subscription Tracking **выключен**: иначе платформа
     допишет в текст письма свою отписку;
   - Click Tracking и Open Tracking выключены. Письмо и так выключает их
     в каждом запросе, но включённые в кабинете — это ловушка для любого
     письма, собранного мимо сервиса.
4. **Ящики** — командой `outreach sender-add --email …` на каждый домен,
   когда его DNS уже настроен: разгон идёт с минуты заведения. Видны
   и включаются на экране «Домены рассылки».
5. `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d` —
   контейнеры пересоздаются с новым `.env` (настройки читаются при старте).
6. **Пробное письмо себе — с каждого домена, до снятия предохранителя:**

   ```bash
   docker compose exec api outreach mail-test --to свой@ящик --sender anna@mail-a.example
   ```

   Письмо то же, что уйдёт донору, только на свой ящик; в базу команда
   не пишет ничего и донора не тратит. Она печатает номер письма
   у платформы, наш `Message-ID` и что проверить в заголовках
   полученного письма: DKIM=pass с `d=mail-a.example`, SPF=pass,
   DMARC=pass, `Message-ID` ровно напечатанный (подменён платформой —
   до первого донора не слать), Reply-To на `replies.mail-a.example`,
   List-Unsubscribe. Потом ответить на письмо: ответ встанет на экране
   «Диалоги», вкладка «Не привязаны», с причиной «Ответ на пробное письмо» —
   так проверяются MX и Inbound Parse. Стоп-лист судит пробу, как настоящую
   отправку: адрес из стоп-листа или на домене из него — отказ до отправки.
7. Всё сошлось на всех доменах — очистить `OUTREACH_ALLOWED_RECIPIENTS`
   и повторить шаг 5.

## Обновление

```bash
cd /srv/outreach-donors && git pull
docker compose -f docker-compose.yml -f docker-compose.prod.yml pull
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

`git pull` нужен не ради кода — код приезжает образом, — а ради самих
файлов компоуза и скриптов. Метка `main` двигается с каждым слиянием;
чтобы прибить версию, задайте `BACKEND_IMAGE` и `WEB_IMAGE` с меткой
по SHA коммита.

### Журналы: переживают выкатку (27.11.2026)

`up -d` пересоздаёт контейнеры, а журнал json-file удаляется вместе с
контейнером: что было до выкатки, прочитать уже нельзя. Поэтому сервисы,
которые выкатка пересоздаёт (API, воркеры, обходчики, `reaper`,
`followups`, фронт), пишут в системный журнал машины — journald
(`x-journal` в `docker-compose.prod.yml`). База, Redis и `migrate`
остались на json-file с потолком: выкатка их не пересоздаёт, а смена
драйвера перезапустила бы базу.

```bash
# нынешний контейнер — как раньше
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs --since 30m reaper
# и прежние контейнеры того же имени — сквозь выкатки (root или группа systemd-journal)
journalctl CONTAINER_NAME=outreach-donors-reaper-1 --since -12h -o cat
journalctl --disk-usage
```

Размер держит journald: по умолчанию не больше 10 % диска и не больше
4 ГБ (`SystemMaxUse`), старое уходит первым. Хранилище должно быть
постоянным — каталог `/var/log/journal`; без него журнал живёт до
перезагрузки машины. Потолок частоты у journald общий на все контейнеры
(сообщения идут от службы docker): по умолчанию 10 000 строк за 30 с —
подавленные строки видны в `journalctl -u systemd-journald`.

### Прокси хоста: правка после установки

`git pull` приносит `deploy/proxy/outreach.conf`, но прокси хоста читает не его, а копию
`/etc/nginx/sites-available/outreach`, которую при выпуске сертификата дописал certbot: блок
443, пути к сертификату, перенаправление с http. Скопировать файл из репозитория поверх —
снять TLS. Поэтому правка этого файла переносится в копию **руками**, теми же строками:

```bash
sudo cp -a /etc/nginx/sites-available/outreach /root/nginx-outreach-$(date +%F).conf  # было
sudoedit /etc/nginx/sites-available/outreach    # перенести правку из deploy/proxy/outreach.conf
sudo nginx -t && sudo systemctl reload nginx
```

Правка 19.11.2026 — журнал без метки отписки: над `log_format outreach_safe` встаёт блок
`map $uri $outreach_log_uri { … }`, а в самом формате `$uri` меняется на `$outreach_log_uri`.
Проверка: `curl -so /dev/null https://outreach.ДОМЕН/api/unsubscribe/check-label`, затем
`sudo tail -n 1 /var/log/nginx/outreach.access.log` — в строке `/api/unsubscribe/-`.

## Роль приложения в базе: переключение (аудит 20.11.2026)

До переключения все сервисы ходят в базу суперпользователем образа Postgres — тем же, что
миграции и бэкапы. Внедрённый в запрос SQL под ним — это вся машина базы: снести таблицы,
переписать журнал действий, прочитать файлы и запустить программу (`COPY … TO PROGRAM`).
Код умеет ходить ролью `outreach_app`: строки всех таблиц — чтение и запись, без DDL и функций
администратора, журнал действий — только дописывать (`docs/SECURITY.md`).

Кто чем ходит:

- **владелец `outreach`** (`POSTGRES_PASSWORD`) — `migrate` (миграции, затем выдача прав роли),
  `scripts/backup.sh` и `scripts/restore.sh`, `psql` в контейнере `postgres` — как и раньше;
- **`outreach_app`** (`POSTGRES_APP_PASSWORD`) — api, worker, worker-quick, worker-contacts,
  worker-sales, worker-sales-bulk, crawler, reaper, followups и консольные команды в их
  контейнерах (`docker compose exec api outreach …`). Пароль роли пуст — они ходят владельцем,
  как до 20.11.2026.

**Выкатка кода переключения не делает.** Без пароля роли `migrate` пишет «пароль роли
приложения не задан — роль не трогается», и всё работает как раньше. Журнал действий под
замком сразу (ревизия `d4f8a2c61e93`): правка и удаление его строк — отказ базы.

**Переключение — отдельным окном**, когда прогоны, обходы и очереди не идут (как любая выкатка):

```bash
cd /srv/outreach-donors
BACKUP_DIR=/srv/backups/outreach-donors KEEP=10 scripts/backup.sh   # копия перед переключением
# 1. Пароль роли — печатными знаками ASCII, проще всего так. Строкой в .env: в .env, снятом
#    с образца до 20.11.2026, её нет — дописать. Копию — в менеджер паролей вместе с .env.
openssl rand -hex 24
$EDITOR .env                       # POSTGRES_APP_PASSWORD=<пароль из строки выше>
# 2. Подъём: migrate заводит роль и выдаёт права, сервисы пересоздаются с новым .env
#    (`restart` нового .env не видит).
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
# 3. Проверка — с трёх сторон
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs migrate | tail -n 3
#    → «роль приложения заведена, права выданы»
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec api \
  python -m backend.shared.database.app_role --check
#    → «Сервис ходит ролью «outreach_app»: без суперправ и DDL, строки пишет, журнал действий
#      только дописывает.» Иначе — список, что не так, и код 1.
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec postgres \
  psql -U outreach -d outreach -tAc \
  "select usename, count(*) from pg_stat_activity where datname = 'outreach' group by 1"
#    → соединения сервисов — у outreach_app; у outreach — только этот psql
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps   # все healthy, кроме migrate
```

- **Вернуть как было:** очистить значение `POSTGRES_APP_PASSWORD` в `.env` (строку оставить
  пустой) и снова `up -d` — сервисы ходят владельцем. Роль остаётся в базе и ничего не делает;
  убрать и её, когда сервисы уже ходят владельцем: `docker compose … exec postgres psql -U outreach
  -d outreach -c 'DROP OWNED BY outreach_app' -c 'DROP ROLE outreach_app'`.
- **Сменить пароль:** новое значение в `.env` и `up -d` — `migrate` задаёт роли новый пароль,
  сервисы пересоздаются с ним. Старые контейнеры между этими шагами держат уже открытые
  соединения, а новые им не откроются — поэтому тоже в окно без прогонов.
- **Права держатся сами.** `migrate` при каждой выкатке приводит роль к задуманному виду:
  права на таблицы и последовательности, отобранные UPDATE и DELETE журнала, атрибуты роли.
  Таблицы новых миграций получают права и без этого (`ALTER DEFAULT PRIVILEGES`). Выданное
  роли руками (TRUNCATE, суперправа) следующая выкатка снимет.
- **Восстановление копии** разворачивает дамп без выдач (`--no-privileges`): копия, снятая после
  переключения, несёт `GRANT … TO outreach_app`, а роль — объект кластера и в дамп базы не входит.
  На новой машине роли может не быть, и первая же выдача уронила бы восстановление целиком.
  Права заново выдаёт `migrate`, который `restore.sh` зовёт сразу после дампа.
- **Владелец обходит замок журнала только осознанно:** `SET LOCAL session_replication_role =
  replica` в транзакции `psql` под `outreach` — так чистят таблицы оснастки тестов. Роли
  приложения это недоступно.

## Вход с кодом: ключ и обязательные роли (23.11.2026)

Две переменные `.env` (`docs/SECURITY.md`, «Вход с кодом из приложения»):

- `AUTH_TOTP_KEY` — ключ шифрования секретов кода в базе. Без него вход как раньше, а включить код
  нельзя: экран скажет «нет ключа шифрования». Ключ рождается здесь, на сервере, и сразу уходит в
  `.env` — ни в терминал, ни в журнал, ни в переписку он не попадает. Копия — вместе с `.env` там же,
  где остальные его секреты: копия базы без ключа кодов не даёт, но и прочитать их без ключа на новой
  машине нечем. Менять ключ — значит сбросить вход с кодом всем, у кого он включён.
- `AUTH_TOTP_REQUIRED_ROLES` — роли, которым код обязателен, через запятую (`admin`, `operator`,
  `donors`, `advertisers`). Пусто — никому. Задан без ключа или с незнакомой ролью — `api` не
  стартует и называет причину в журнале. Решение человека: включать, когда люди этих ролей готовы
  поставить приложение (Google Authenticator, Microsoft Authenticator, Aegis, менеджер паролей с
  кодами).

```bash
cd /srv/outreach-donors
# 1. Ключ — один раз: строки ещё нет или она пустая — родить и дописать. Значение не печатается.
grep -q '^AUTH_TOTP_KEY=.' .env || {
  sed -i '/^AUTH_TOTP_KEY=/d' .env
  printf 'AUTH_TOTP_KEY=%s\n' "$(openssl rand -base64 32)" >> .env
}
grep -c '^AUTH_TOTP_KEY=.' .env   # → 1 (сама строка не показывается)

# 2. Когда решено — обязательные роли, тоже строкой в .env:
#    AUTH_TOTP_REQUIRED_ROLES=admin

# 3. Пересоздать API с новым .env (`restart` нового .env не видит)
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d api
docker compose logs --tail=50 api   # отказ старта — здесь, словами
```

Админ потерял телефон и коды восстановления, а другого админа нет:
`docker compose exec api outreach user-totp-reset --email …` — секрет и коды удалены, сеансы
учётки закрыты; роль требует код — при следующем входе учётка включит его заново.

## Корень контейнеров только для чтения (аудит 23.11.2026)

Все контейнеры стартуют с `read_only: true`: код, библиотеки, конфиг nginx и статику фронта
не перепишет никто, в том числе root внутри контейнера. Писать можно только:

- в тома данных — `pgdata` (база) и `redisdata` (очередь);
- в `tmpfs` с потолком и без права исполнять (`noexec,nosuid,nodev`): `/tmp` 64 МБ у сервисов
  из образа сервера (отметки о жизни циклов, загрузки с экрана больше 1 МБ, копия CSV продаж),
  `/var/run/postgresql` 1 МБ у базы (сокет), `/var/cache/nginx` 128 МБ и `/run` 1 МБ у web
  (тела запросов и ответы api, pid).

Почему места и размеры такие — комментарии в `docker-compose.yml`; сверяет их
`tests/test_deploy_hardening.py`. tmpfs — память контейнера, и живёт он до пересоздания:
сохранять туда нечего.

**Выкатка** — обычная (раздел «Обновление»), с двумя отличиями:

- пересоздаются **все** контейнеры, база и очередь тоже: настройка новая у каждого. Простой
  короткий, как при выкатке прав 20.11.2026; выкатывать, когда прогоны, обходы и очереди не
  идут. Миграций в правке нет;
- образ web новый: в `deploy/nginx.conf` потолок буфера ответа (`proxy_max_temp_file_size`).

```bash
C="docker compose -f docker-compose.yml -f docker-compose.prod.yml"
$C ps                                       # все healthy, migrate — Exited (0)
docker inspect -f '{{.Name}} {{.HostConfig.ReadonlyRootfs}}' $($C ps -q)   # у всех true
$C exec -T api touch /app/x                 # → «Read-only file system»: так и должно быть
$C logs web | grep 'can not modify'         # строка скрипта образа nginx — не ошибка
```

**Откат** — прежний хэш: образы и компоуз одного коммита. `read_only` и tmpfs живут в
компоузе, и прежний образ при новом компоузе их не снимет, а `git merge --ff-only` назад не
ходит — компоуз возвращается явно. Миграций нет — вниз ничего не нужно.

```bash
git checkout <прежний sha> -- docker-compose.yml   # компоуз до правки
#   образы прежнего sha — как при выкатке (pull :<sha> и tag :main)
$C up -d                                         # снова пересоздаёт все контейнеры
git checkout HEAD -- docker-compose.yml          # после починки — компоуз ветки обратно
```

**Сервис не встал или стал `unhealthy`:**

```bash
$C ps                                                    # кто: Restarting или unhealthy
$C logs --tail=100 <сервис>                              # причина словами
docker inspect --format '{{json .State.Health}}' <контейнер>   # вывод проверки здоровья
$C exec <сервис> df -h /tmp                              # у web — /var/cache/nginx
```

- `Read-only file system` — сервис пишет в новое место, путь — в той же строке. Чинить правкой
  в коде: tmpfs с потолком в `docker-compose.yml` и строка в тесте или отказ от записи. До
  правки — откат на прежний хэш.
- `No usable temporary directory` — у сервиса нет `/tmp`: новый сервис без якоря
  `x-backend-hardening`.
- `No space left on device` (у nginx — `[crit] … (28: …)`) — tmpfs заполнен: потолок мал для
  этой нагрузки или кто-то не убирает за собой; `df -h` покажет.
- Включат браузерную ступень (playwright в образе) — Chromium пишет профиль и кэш: ему нужен
  свой tmpfs, проверенный запуском, иначе он упадёт на `Read-only file system`.

**Файлы в контейнер и из него — через stdin и stdout.** `docker cp` в контейнер с корнем
только для чтения отказывает, а tmpfs не видит вовсе. Скрипты через stdin с `-w /tmp`
работают как раньше.

```bash
$C exec -T api sh -c 'cat > /tmp/list.csv' < list.csv
$C exec -T api cat /tmp/out.csv > out.csv
```

## Бэкапы и восстановление

```bash
scripts/backup.sh                                   # снять копию и выгрузить её
scripts/offsite.sh list                             # какие копии лежат в хранилище
scripts/offsite.sh unseal <скачанная копия>         # расшифровать: спросит закрытый ключ
scripts/restore.sh backups/2026-09-21-2030          # покажет, что сделает
scripts/restore.sh backups/2026-09-21-2030 --yes    # выполнит
```

Каждую ночь (`backup.cron`, три часа по часам сервера) `scripts/backup.sh` снимает
дамп, кладёт его в `/srv/backups/outreach-donors` (там живут три последние
копии — на быстрый откат) и выгружает в S3-совместимое хранилище вне машины
— Cloudflare R2 или Backblaze B2 — через `scripts/offsite.sh`: rclone
в контейнере закреплённой версии, ставить на машину ничего не нужно.
**«Выгружено» — это проверено:** после копирования rclone заново читает
хранилище и сверяет размер и MD5 каждого файла; не сошлось — бэкап упал.

**Наружу уезжает только зашифрованный дамп** (age, с 15.12.2026): в нём база
контактов и переписки, а ключ хранилища лежит на сервере. На сервере — только
открытый ключ (`BACKUP_AGE_RECIPIENT`), им можно зашифровать, но не открыть;
закрытый — у владельца в менеджере паролей. Открытый ключ не задан или `age`
не установлен — выгрузки нет и приходит тревога: открытая копия не уедет молча.
Копии на самой машине не зашифрованы: их читает только root, как и базу.

**Любой отказ — тревога в Telegram:** компоуз не ответил, дамп не снялся или
оказался не архивом pg_dump, хранилище не пустило, копия легла не целиком.
Хранилище не настроено — копия остаётся на машине, скрипт говорит об этом
вслух и тревогой. Бэкап, который не запустился вовсе (крон не стоит, машина
спала), о себе сказать не может — его ловит сторож здоровья: свежей копии
нет дольше двух дней.

**Сроки копий: семь дневных и четыре недельные.** Каждая копия ложится на полку
`daily/` и живёт там 7 дней; первая копия через семь дней после последней
недельной ложится ещё и в `weekly/` — на 28. Глубину держит хранилище: старые
копии удаляет **правило жизненного цикла бакета**, а не скрипт. В бакете
включены версии: удалённая по сроку или перезаписанная копия лежит прежней
версией ещё столько же, и только потом уходит совсем. Места поэтому нужно
примерно на двадцать два дампа, а не на одиннадцать.

**Ключу сервера удалять запрещено** — политикой бакета, вместе с версиями,
сроками и самой политикой (`scripts/offsite.sh rules`, раздел «Новый ключ
хранилища»). Тот, кто получил машину, не сотрёт вместе с ней и копии.

Ручной запуск перед выкаткой — тот же скрипт и тот же путь в хранилище:
`BACKUP_DIR=/srv/backups/outreach-donors KEEP=10 scripts/backup.sh`.
Выгрузку можно выключить на один запуск: `BACKUP_UPLOAD= scripts/backup.sh`;
своя команда в `BACKUP_UPLOAD` (Storage Box, rsync; `{}` — каталог копии)
заменяет хранилище целиком.

### Копия вне машины и тревоги: шаги владельцу

Где что лежит на сервере — в двух файлах рядом с компоузом, оба `chmod 600`.
Кроны читают их сами (`scripts/ops_env.sh`), поэтому ночной бэкап и ручной
запуск перед выкаткой выгружают одинаково.

| Файл | Что | Кто читает |
|---|---|---|
| `/srv/outreach-donors/.env` | `ALERT_TELEGRAM_BOT_TOKEN`, `ALERT_TELEGRAM_CHAT_ID` | контейнеры (остановленный прогон) и кроны хоста |
| `/srv/outreach-donors/.env.ops` | `BACKUP_S3_*` — хранилище, `BACKUP_AGE_RECIPIENT` — открытый ключ копий | только кроны хоста |

Ключи хранилища — не в `.env`: компоуз отдаёт `.env` в контейнеры целиком,
и ключ от копий оказался бы в сервере, смотрящем в интернет.

1. **Хранилище — одно из двух, оба с бесплатным уровнем в 10 ГБ.**
   Лежит в нём до двадцати двух дампов («Сроки копий» выше) плюс ручные
   перед выкатками; дамп базы разработки — полмегабайта, боевой — `du -sh
   /srv/backups/outreach-donors/*`. На копии больше бесплатного уровня
   выбирайте платное хранилище, лучше с политиками бакета.
   - **Cloudflare R2.** R2 → Create bucket (например, `outreach-backups`).
     R2 → API → Manage API tokens → Create API token: права **Object Read & Write**,
     только этот бакет. Кабинет покажет Access Key ID, Secret Access Key
     (один раз) и адрес `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`.
     Бакет → Settings → Object lifecycle rules → Add rule, два правила:
     `outreach-donors/daily/` — удалять через **7 дней**,
     `outreach-donors/weekly/` — через **28**. Cloudflare просит платёжные
     данные даже для бесплатного уровня.
   - **Backblaze B2.** Buckets → Create a Bucket: приватный, шифрование
     включить. Адрес — на карточке бакета (`s3.<регион>.backblazeb2.com`).
     Application Keys → Add a New Application Key: только этот бакет,
     Read and Write — кабинет покажет keyID и applicationKey (один раз).
     Бакет → Lifecycle Settings → свои правила: `outreach-donors/daily/` —
     скрывать через **7** дней, удалять скрытое ещё через **7**;
     `outreach-donors/weekly/` — **28** и **28**.
     Ключ без права удалять (`deleteFiles`) выпускается только из их
     консольной утилиты — по желанию: скрипту это право не нужно.
   - **Другое S3-совместимое** (например, Hetzner Object Storage):
     `BACKUP_S3_PROVIDER=Other` и `BACKUP_S3_REGION` задать явно. Если
     хранилище знает версии, сроки и политики бакета, их ставит одна команда —
     `scripts/offsite.sh rules set`, затем `scripts/offsite.sh rules lock`:
     в кабинете Hetzner этого нет, там только бакет и ключи.
2. **Бот.** В Telegram — @BotFather → `/newbot` → имя → он пришлёт токен
   вида `123456789:AA…`. Написать новому боту что угодно (или добавить его
   в группу и написать там `/start@имя_бота`), затем с сервера:
   `curl -s "https://api.telegram.org/bot<ТОКЕН>/getUpdates"` — номер чата
   в `"chat":{"id":…}` (у группы он отрицательный).
3. **Значения.** Бот — две строки в `/srv/outreach-donors/.env`:
   ```bash
   ALERT_TELEGRAM_BOT_TOKEN=123456789:AA…
   ALERT_TELEGRAM_CHAT_ID=123456789
   ```
   Хранилище — отдельный файл:
   ```bash
   sudo install -m 600 /dev/null /srv/outreach-donors/.env.ops
   sudo $EDITOR /srv/outreach-donors/.env.ops
   # BACKUP_S3_ENDPOINT=https://<ACCOUNT_ID>.r2.cloudflarestorage.com
   # BACKUP_S3_BUCKET=outreach-backups
   # BACKUP_S3_ACCESS_KEY_ID=…
   # BACKUP_S3_SECRET=…
   # BACKUP_AGE_RECIPIENT=age1…
   ```
   Ключ шифрования — пара, и делается она **не на сервере**, а у владельца:
   `age-keygen` напечатает закрытый ключ (`AGE-SECRET-KEY-1…`) и открытый
   (`age1…`). Закрытый — сразу в менеджер паролей: без него копии не открыть
   никому. Открытый — в `.env.ops`. На сервере нужен сам `age`:
   `sudo apt install age`.
   Затем `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d`:
   `.env` доезжает до контейнеров только пересозданием, `restart` его не видит.
4. **Кроны** — шаг 6 первой выкатки: `backup.cron` и `healthwatch.cron`
   в `/etc/cron.d/` (имена без точки: cron молча пропускает файлы с точкой).
5. **Проверка — каждое звено своим способом:**
   ```bash
   cd /srv/outreach-donors
   scripts/alert.sh "проверка с хоста"                        # сообщение в чате
   docker compose exec api python -m backend.shared.alerts "проверка из контейнера"
   BACKUP_DIR=/srv/backups/outreach-donors KEEP=10 scripts/backup.sh
   #   → «Проверено в хранилище: … каждый файл того же размера и хеша»
   scripts/offsite.sh list                                     # копия видна в хранилище
   BACKUP_DIR=/srv/backups/outreach-donors scripts/healthwatch.sh && cat .healthwatch.state
   #   → тишина и пустой файл: всё здорово
   ```
6. **`.env` и `.env.ops` в бэкап не входят** — их копия у владельца
   (менеджер паролей). Без `OUTREACH_INBOUND_SECRET` не откроется ни одна
   ссылка отписки из уже отправленных писем, без ключей хранилища не
   достать и сами копии, а без закрытого ключа age их не открыть.

### Новый ключ хранилища

Запрет стоит **на ключ, а не на сервер**: у нового ключа его нет. Поэтому после
замены ключа запрет ставится заново, и ставит его сам новый ключ:

```bash
cd /srv/outreach-donors
# 1. В кабинете хранилища — новая пара ключей в том же проекте.
# 2. Две строки BACKUP_S3_ACCESS_KEY_ID и BACKUP_S3_SECRET — в .env.ops.
scripts/offsite.sh rules state             # версии, сроки, кому что запрещено
scripts/offsite.sh rules lock              # запрет — нынешнему ключу
scripts/offsite.sh rules probe             # пробный файл и попытки снять правила: ждём отказы
BACKUP_DIR=/srv/backups/outreach-donors KEEP=10 scripts/backup.sh   # копия новым ключом
# 3. Старую пару удалить в кабинете.
```

**Поменять сроки или снять запрет ключ сервера не может** — для этого он и стоит.
Нужен другой ключ того же проекта: выпустить его в кабинете, выполнить
`scripts/offsite.sh rules set` с ним в окружении (`BACKUP_S3_ACCESS_KEY_ID`,
`BACKUP_S3_SECRET`; в файл не класть) и сразу удалить. `set` пишет версии и сроки
и политику не трогает: запрет ключу сервера остаётся.

### Восстановление из хранилища

Восстановление затирает базу: сначала — копия того, что есть сейчас. Её снимает сам
`restore.sh` (с 19.11.2026), в свой каталог `BEFORE_RESTORE_DIR`; копия в хранилище —
по желанию, первой строкой ниже.

```bash
cd /srv/outreach-donors
BACKUP_DIR=/srv/backups/outreach-donors KEEP=10 scripts/backup.sh   # по желанию: копия ещё и в хранилище
scripts/offsite.sh list                    # размер дампа, время выгрузки, имя копии
scripts/offsite.sh fetch 2026-09-27-030000 /srv/backups/outreach-donors-restore
#   скачает и сверит с хранилищем; не сошлось — копию не предлагает
scripts/offsite.sh unseal /srv/backups/outreach-donors-restore/2026-09-27-030000
#   спросит закрытый ключ вслепую и расшифрует дамп рядом; ключ на диск не ложится
export BEFORE_RESTORE_DIR=/srv/backups/outreach-donors-before-restore
scripts/restore.sh /srv/backups/outreach-donors-restore/2026-09-27-030000         # покажет, что сделает
scripts/restore.sh /srv/backups/outreach-donors-restore/2026-09-27-030000 --yes   # выполнит
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps                # все healthy
```

- Скачивать — **в отдельный каталог**, не в `/srv/backups/outreach-donors`:
  там ротация бэкапа считает каждую папку копией. По той же причине копия
  нынешней базы ложится в свой каталог: ротация снесла бы самые старые копии,
  а среди них бывает та, из которой восстанавливают.
- `restore.sh` снимает копию нынешней базы (не снялась — не делает ничего),
  останавливает всех, кто пишет, разворачивает дамп **одной транзакцией** и без выдач
  (`--no-privileges`), догоняет схему миграциями — тот же `migrate` заново выдаёт права роли
  приложения — и печатает, сколько доменов в базе. Упал pg_restore —
  база осталась прежней; на любом отказе скрипт называет шаг и команду, которой
  поднять остановленных. Нынешняя база битая и дамп с неё не снимается —
  `--yes --without-current-copy`. Схема копии новее
  кода (код откатили) — поднимать образом того же коммита
  (`BACKEND_IMAGE` с меткой по SHA): вниз миграции не идут.
- Пока идёт восстановление, сервисы остановлены — сторож может прислать
  «сломалось» и следом «восстановилось». Это оно.
- **Машины нет совсем:** новая по разделу «Подготовка машины», код
  `git clone`, `.env` и `.env.ops` из копии владельца, стек целиком —
  `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d`
  (пустая база с миграциями), затем `fetch`, `unseal` и `restore.sh` как выше:
  он останавливает пишущих, а останавливать и запускать можно только
  то, что уже поднято.

**Проверить копию, не трогая боевую базу** — скачать и расшифровать, как выше,
затем развернуть её в одноразовый postgres рядом и посчитать строки:

```bash
docker run -d --name restore-check -e POSTGRES_USER=outreach \
  -e POSTGRES_PASSWORD=check -e POSTGRES_DB=outreach postgres:16-alpine
# По TCP: временный сервер начальной настройки слушает только сокет,
# и готовность по сокету наступает раньше настоящей.
until docker exec restore-check pg_isready -h 127.0.0.1 -U outreach -q; do sleep 1; done
# `--no-privileges`: роли outreach_app в одноразовом сервере нет, и выдачи ей из копии
# только засыпали бы вывод отказами (аудит 20.11.2026).
docker exec -i restore-check pg_restore -U outreach -d outreach --no-privileges \
  < /srv/backups/outreach-donors-restore/2026-09-27-030000/outreach.dump
docker exec restore-check psql -U outreach -d outreach -tAc 'select count(*) from domains'
docker rm -fv restore-check
rm -r /srv/backups/outreach-donors-restore/2026-09-27-030000   # расшифрованный дамп не оставлять
```

**Восстановление проверено** 21.09.2026 на машине разработки: снятая
копия развёрнута в пустую базу, схема и содержимое совпали. 28.09.2026 —
вся цепочка через хранилище (MinIO вместо R2): база разработки (21 таблица,
4 969 строк) → `backup.sh` → хранилище (сверка rclone и отдельно листинг
с MD5) → `offsite.sh fetch` → `restore.sh` в одноразовую базу: все 21 таблица
совпали по числу строк и MD5 содержимого. 15.12.2026 — боевая копия из
настоящего хранилища: скачана, расшифрована ключом владельца, развёрнута
в одноразовую базу. С R2 и B2 — ещё нет: выгрузку проверяет шаг 5 выше.

## Чего здесь ещё нет

- **Замера `docker stats` под нагрузкой.** Лимиты в `docker-compose.prod.yml`
  — оценка от объёмов, а не измерение. Их придётся пересчитать после
  первого настоящего прогона на машине; до этого 32 ГБ — расчёт, а не факт.
- **Выкатки как таковой.** 24.09.2026 решение пересмотрено: катим без
  почты, почту подключаем на боевой машине (раздел выше).
