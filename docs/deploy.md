# Развёртывание и восстановление

Артефакты рассчитаны на Linux/Ubuntu, Docker Engine и Docker Compose ≥2.24.4. Production VPS ещё необходимо проверить отдельно: назначение машины, другие сервисы, ОС/CPU/RAM, свободный диск, доступ, время. Эти команды не являются разрешением менять чужие сервисы или выполнять реальные закупки.

## Конфигурация и чистый запуск

Рабочий каталог примеров — `/opt/tg-smm`; именованный Compose-проект — `tg-smm`. Скопировать проект в отдельный каталог. Секреты остаются у владельца, `.env` не коммитится и исключён из Docker build context.

```bash
cd /opt/tg-smm
cp .env.example .env
chmod 600 .env
```

Заполнить `BOT_TOKEN`, первоначальные `ADMIN_IDS`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` и `DATABASE_URL`. В DSN используется хост `db`, порт `5432`, тот же пользователь/БД; специальные символы пароля требуют URL-кодирования в DSN. `POSTGRES_PASSWORD` не имеет production-default. Ключи панелей передать отдельно; наличие ключа не доказывает проверенность capability. Перед публичной эксплуатацией получить все обязательные evidence из `docs/acceptance.md`.

```bash
docker compose config --quiet
docker compose build bot migrate
docker compose up --detach --wait db
docker compose run --rm --no-deps migrate
docker compose up --detach --no-deps bot
docker compose run --rm --no-deps bot tg-smm health
docker compose run --rm --no-deps bot tg-smm acceptance
docker compose ps
```

`up bot` также проверяет успешное завершение одноразового сервиса `migrate` перед запуском. Миграция не спрятана в старте каждой копии бота. Повторные ручные миграции сериализуются PostgreSQL transaction advisory lock; проверка двух параллельных запусков описана в evidence ниже. Бот и мигратор используют один образ. В `Dockerfile` Python 3.14 и uv закреплены digest, production-зависимости устанавливаются `uv sync --locked --no-dev --no-editable` с компиляцией bytecode. Runtime запускает установленный `tg-smm` без повторной синхронизации, UID/GID 10001, read-only root filesystem и `/tmp` tmpfs. Образ PostgreSQL 18 также закреплён digest.

PostgreSQL не публикует порт; БД подключена только к внутренней сети `private`. Volume монтируется в `/var/lib/postgresql`, ожидаемый PGDATA — `/var/lib/postgresql/18/docker`. У бота отдельная сеть для исходящих Telegram/provider-запросов. Не масштабировать `bot`: один токен — один polling consumer. Docker healthcheck использует `tg-smm health --require-runtime`; обычная команда `health` проверяет БД и применяется также в изолированном restore без работающего polling. Docker `unhealthy` сам по себе не перезапускает процесс; `restart: unless-stopped` действует после выхода процесса. При деградации проверить heartbeat фоновых задач и причину завершения.

```bash
docker compose exec -T db sh -eu -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -c "SHOW data_directory"'
```

Проверка сохранности volume: записать тестовые данные на отдельном тестовом проекте, пересоздать контейнер БД без удаления volume, сверить данные. `docker compose down --volumes` удаляет БД и не входит в штатные процедуры. Логи ограничены 30 файлами по 10 MB на контейнер; это ограничение объёма, а не доказанная календарная ретенция 30 дней. Бизнес-история/аудит не очищаются этой политикой.

## Ежедневные локальные копии

Для `deploy/backup.py` достаточно host Python ≥3.10 и Docker CLI; Python-зависимости приложения на хосте не нужны. Скрипт вызывает `pg_dump` из PostgreSQL 18 контейнера. Копии публикуются атомарно отдельными каталогами: `database.dump` (custom format) и `manifest.json` с UTC, размером, SHA-256, Alembic revision и image ID работающего бота. Сначала проверяются exit code, размер и `pg_restore --list`; ошибка не запускает retention. SHA-256 защищает от случайного повреждения, не заменяет полное пробное восстановление.

```bash
sudo install -d -m 700 /var/backups/tg-smm
sudo env TG_SMM_ENV_FILE=/opt/tg-smm/shared/.env python3 /opt/tg-smm/current/deploy/backup.py create --project-directory /opt/tg-smm/current --env-file /opt/tg-smm/shared/.env --project tg-smm
sudo python3 /opt/tg-smm/current/deploy/backup.py check
```

Хранятся до **трёх последних проверенных копий** с общим пределом **512 MiB**. Дневные копии и копии перед деплоем используют одну ротацию, поэтому отдельный бесконечный набор для обновлений не создаётся. `--keep` и `--max-total-bytes` меняют эти пределы. В размер входят dump, manifest и остальные файлы каталога; старые проверенные копии удаляются только после проверки и атомарной публикации новой. Новая копия, которая сама не помещается в предел, отклоняется с сохранением прежних. Поток `pg_dump` ограничен по размеру и останавливается при превышении. При создании временной копии кратковременно требуется место сверх лимита опубликованных копий — не более ещё одного ограниченного dump и manifest.

Каталог 0700, файлы при запуске CLI создаются с umask 0077. До начала новой копии требуется минимум **5 GiB** свободного места либо удвоенный размер последней копии, если он больше; порог задаётся `--min-free-bytes`. Повреждённые копии и неизвестные файлы не удаляются молча: они учитываются в размере, повреждённая копия блокирует новые записи и требует разбора. Если защищённые файлы мешают соблюсти размер, скрипт сообщает об ошибке, не уничтожая последнюю пригодную копию. Параллельный backup блокируется file lock. Проверка возраста (>26 часов), всех копий, их общего размера, количества и свободного диска выдаёт ненулевой exit code и `BACKUP ALERT` при нарушении. На момент настройки база занимала около 43 MB, сжатый dump — около 3.1 MB; три такие копии займут примерно 10 MB, но это измерение, а не гарантия будущего размера.

```bash
sudo install -m 644 deploy/systemd/tg-smm-backup* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tg-smm-backup.timer tg-smm-backup-check.timer
sudo systemctl start tg-smm-backup.service
sudo systemctl status tg-smm-backup.service
sudo systemctl list-timers 'tg-smm-backup*'
```

Backup запускает ОС ежедневно около 02:15 UTC; проверка возраста/диска — ежечасно. `OnFailure` пишет ERROR в journal/syslog через `deploy/backup-alert.sh`. Для доставки оператору подключить имеющийся мониторинг журнала или принадлежащий владельцу executable `/etc/tg-smm/backup-alert`, который получит один безопасный текстовый аргумент. Репозиторий не настраивает внешнюю рассылку. До production проверить фактическую доставку тестового оповещения; наличие unit-файла не означает доставленное сообщение.

Копии находятся на том же VPS. Они не обеспечивают восстановление после потери всего VPS/диска; offsite пользователь отложил. Восстановление в течение рабочего дня возможно при пригодной копии и ресурсах. После ежедневной копии остаётся потенциальный пробел данных и внешних операций.

## Учебное восстановление в отдельную БД

Рабочий production-бот не запускается из восстановленной копии автоматически. Сначала создать отдельный `.env.restore`: фиктивный Telegram token, тестовые ADMIN IDs, новые локальные `POSTGRES_*`, DSN только `@db:5432/<POSTGRES_DB>`, `RECOVERY_MODE=read_only`, пустые реальные ключи панелей. Выбрать образ того же release, что manifest; для проверки миграции новой версии записать это отдельным шагом отчёта. Указать `TG_SMM_IMAGE` при необходимости. Проверить копию:

```bash
python3 deploy/backup.py verify --backup-directory /var/backups/tg-smm/backup-YYYYMMDDTHHMMSSffffffZ
python3 deploy/restore-check.py /var/backups/tg-smm/backup-YYYYMMDDTHHMMSSffffffZ --project-directory /opt/tg-smm --env-file /opt/tg-smm/.env.restore --project tg-smm-restore-drill1
```

Скрипт отказывает существующему проекту/volume, создаёт новую БД без host-порта, восстанавливает dump в одной транзакции с `--exit-on-error`, затем выполняет `migrate`, `freeze-restored --confirm-recovery`, `health`, `acceptance`. На всех этапах до старта приложения **внешний env** принудительно содержит `RECOVERY_MODE=read_only`; Compose override удаляет исходящую сеть бота. Polling не запускается. Поэтому из восстановленного проекта нет маршрута к Telegram/provider API. Исходная БД не перезаписывается. Оставшиеся контейнер/volume сохраняются для проверки, включая ошибочный прогон.

`freeze-restored` переводит старые READY/SENDING в UNKNOWN, а ещё не авторизованные mutable purchase intents — в RESTORED_QUARANTINE. Архивная READY могла фактически уйти после времени копии. Связанные пакеты получают PAUSED/RESTORE_GAP; PENDING/APPROVED согласования истекают с EXPIRED_RECOVERY, старые диалоги удаляются. Необработанные inbox updates получают SKIPPED_RECOVERY, ожидающие уведомления — SKIPPED с удалением document payload: старое подтверждение или экспорт после restore не воспроизводятся автоматически. Для новых действий нужна новая проверка и подтверждение после решения оператора.

Оператор сверяет пользователей/права, число заказов и внешние номера, финансовые суммы отдельно по валютам, резервы/возвраты, исходные UUID/данные `order_events` и `audit_events`, версии схемы и аккаунтов панели (`account_ref`/credential fingerprint). История переходов и аудит защищены DB triggers от UPDATE/DELETE/TRUNCATE; новые переходы quarantine добавляются отдельными событиями. Проверить заполнение outcome/correlation_id в аудите и наличие trigger definitions после restore. Fingerprint служит идентификатором версии учётных данных, не заменяет ключ. Сохранить отчёт CLI, digest копии/образа, время восстановления и evidence нулевого внешнего egress. Полное восстановление проверяет payload архива; checksum/TOC по отдельности этого не доказывают.

После сверки остановить **только тестовый** проект (указать тот же `--env-file`, `TG_SMM_ENV_FILE` и имя проекта):

```bash
TG_SMM_ENV_FILE=/opt/tg-smm/.env.restore RECOVERY_MODE=read_only docker compose --env-file /opt/tg-smm/.env.restore --project-name tg-smm-restore-drill1 --file compose.yaml --file deploy/compose.restore.yaml down
```

Команда сохраняет тестовый volume. Его удаление — отдельное подтверждённое действие после проверки имени. Для настоящего восстановления остановить исходного бота, сохранить исходную БД и использовать новый проект/volume. Сверить окно внешних действий после backup чтением официального API/истории или вручную, не replay закупок. Только отдельное решение оператора разрешает новые подтверждения. Старая замороженная очередь остаётся на индивидуальной сверке.

## Обновление и откат

Зафиксировать текущий image ID/release, schema revision, успешную копию и достаточный диск. Остановить бот с grace period 60 секунд: новые действия не начинаются, исходы незавершённых запросов требуют сверки. Собрать новый неизменяемый tag (`TG_SMM_IMAGE`) и записать release (`TG_SMM_RELEASE`). Сначала `docker compose run --rm --no-deps migrate`, затем `docker compose up --detach bot`, диагностика и согласованный read-only smoke. Не использовать реальные add/cancel/refill как неявный smoke.

Откатить на сохранённый предыдущий образ можно только при совместимой схеме. Автоматического downgrade БД нет. При несовместимой схеме — отдельное восстановление с учётом внешних действий после копии. Major-обновление PostgreSQL требует отдельного pg_upgrade/dump-restore и проверки; смена major тега не является процедурой обновления.

## Границы проверки

Локальный прогон 7 декабря 2026 года сохранён в [final-integration-20261207.json](../deploy/evidence/final-integration-20261207.json): сборка, пустая PostgreSQL 18, immutable миграция 0001 и нулевой Alembic diff до/после restore; расширенная quarantine всех шести mutable состояний, согласований, диалога, inbox/outbox; сохранение UUID/внешних номеров, проводок, резервов и версий аккаунтов. Два migrate наблюдались ожидающими advisory lock 774730981107; оба завершились успешно с единственной revision 0001. Двенадцать UPDATE/DELETE/TRUNCATE probes для order_events/audit_events отклонены SQLSTATE 23514 до и после restore. Девять исходных событий и исходный аудит сохранили UUID/данные; quarantine добавил шесть событий, повтор freeze не добавил переходов. Outcome/correlation_id заполнены. Отдельно проверен отказ runtime health при устаревшем polling heartbeat. Изолированное восстановление заняло 11,1 секунды на локальной тестовой среде; эта длительность не является измерением production VPS. Точный образ и checksum dump записаны в evidence.

Финальный локальный образ `tg-smm:verified-local` — `sha256:5b9af6be13845d17e9b8b0818ba18defa7f014f0c7a2f0090a5fd393ff56d33e`. Это тот же образ, на котором выполнен полный final schema/restore-прогон. Дополнительно проверены установленный CLI, `health --require-runtime`, `support-bundle`, `inbox-retry` и `inbox-skip` через help без сети, с UID 10001 и read-only root. Image ID и хеши миграций, integrity DDL, моделей, настроек, lock и AST функции `freeze_restored` записаны в evidence.

CI устанавливает lock на Python 3.14, запускает Ruff/mypy/pytest с временной PostgreSQL 18, fake Telegram/provider и без production-секретов. Отдельный unittest проверяет повреждение архива, ошибку dump без потери последней копии, retention, устаревание, приватность каталога и атомарную публикацию. Проверки live API, реального VPS, производительности, доставки оповещений и действий оператора записываются отдельно в приёмку; их не заменяет зелёный unit suite.
