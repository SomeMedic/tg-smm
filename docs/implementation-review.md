# Критический просмотр реализации tg-smm

Дата: 7 декабря 2026 года. Основание: `PLAN.md`, `docs/requirements-decisions.md`, `docs/architecture.md`, `.omx/plans/prd-tg-smm.md`, `.omx/plans/test-spec-tg-smm.md` и `docs/ux-and-bulk-format.md`.

Это журнал девяти обнаруженных дефектов и их исправлений, а также отдельного внутреннего разрыва истории/аудита/ограничений БД из §8/TC41/TC45. Проверялись прикладные сценарии заказов, модели БД, отчётность, CLI восстановления и пересечения с UI/worker. Финальная сверка ограничена уже известными местами и существующими регрессиями. Все девять находок и внутренний разрыв закрыты локальным кодом и проверками: **PASS_LOCAL**. Незакрытого P0 из этого набора при сверке не обнаружено. Общая граница приёмки ведётся отдельно в [docs/acceptance.md](acceptance.md).

Код приложения, production-данные и настройки провайдеров проверяющий не изменял. После исходного read-only просмотра отдельно добавлен согласованный набор `tests/test_operations_cli_db.py`. Воспроизведения и тесты выполнялись на локальной тестовой PostgreSQL в отдельных временных схемах. Реальные Telegram/provider-запросы не выполнялись.

## Обязательные бизнес-границы

- D-008: только отдельно согласованная подписка с неизвестным будущим расходом может быть исключением из гарантированного денежного потолка; неизвестная единица цены обычной услуги не превращает её в такую подписку.
- D-019: экономический месяц списания отличается от времени обнаружения. Позднее наблюдение не переносит расход в текущий месяц.
- D-020: ADMIN не получает персональный cap, но подтверждения, учёт, баланс и защита от дублей сохраняются.
- D-021: approval запускает только точное, ещё действующее условное намерение; изменённый контекст требует нового подтверждения.
- D-022: risk-release оставляет UNKNOWN и не разрешает повторную отправку.
- D-023: автоматическое возобновление касается только NEVER_SENT текущего подтверждённого состава. Успехи, известные отказы и UNKNOWN автоматически не повторяются.

## Исправление → регрессия

Таблица связывает исправления с регрессиями, вошедшими в итоговый прогон: **607 passed, 0 failures/errors/skips**, реальная PostgreSQL 18 с отдельной схемой каждого теста. Результат сохранён в [машиночитаемой сводке](verification-results.json). Проверяющий не запускал параллельный PostgreSQL-прогон; единый запуск выполнил лидер. Результаты отдельных предшествующих наборов приведены ниже и не суммируются с 607.

| Находка | Исправление в текущем коде | Существующие регрессии |
| --- | --- | --- |
| IR-01, P0 | `account_ref` и отпечаток ключа; новая identity при смене reference; явное подтверждение ротации; проверка binding перед HTTP | [test_accounts_db.py](../tests/test_accounts_db.py): `test_guard_is_pure_and_requires_exact_key_binding_and_identity`, `test_new_key_remains_blocked_until_explicit_human_proof`; [test_bootstrap_db.py](../tests/test_bootstrap_db.py): `test_different_reference_creates_new_identity_without_migrating_history`; [test_worker_db.py](../tests/test_worker_db.py): `test_every_worker_http_path_rejects_mismatched_account_credentials` |
| IR-02, P1 | Общий `quote` для create/refresh, полный новый snapshot и денежная валидация; UNCAPPED только для подтверждённой подписки | [test_orders_db.py](../tests/test_orders_db.py): `test_refreshed_preview_uses_current_currency_unit_schema_and_account` для order/batch, `test_old_approval_cannot_authorize_changed_currency_or_pricing_unit`, `test_uncapped_subscription_requires_explicit_approval_even_for_admin`; [test_worker_db.py](../tests/test_worker_db.py): `test_pricing_unit_change_at_same_rate_needs_new_confirmation` |
| IR-03, P1 | Отбор по экономической дате/месяцу; отдельные признание, точность даты и происхождение | [test_operations_cli_db.py](../tests/test_operations_cli_db.py): `test_report_uses_economic_date_and_retains_bot_external_provenance`, `test_late_allocation_moves_one_report_fact_without_rewriting_recognition` |
| IR-04, P1 | Quarantine всех шести изменяемых архивных состояний, истечение approvals, сброс Dialog без изменения денег | [test_operations_cli_db.py](../tests/test_operations_cli_db.py): `test_freeze_quarantines_all_archived_intents_without_financial_effects`; [test_reconciliation_db.py](../tests/test_reconciliation_db.py): `test_quarantined_add_requires_manual_proof_without_new_hold_or_period`, `test_restored_generation_never_reuses_previous_consent_for_ready_remainder` |
| IR-05, P1 | Общая ADMIN-блокировка до пользовательских строк сериализует изменение множества владельцев | [test_conversations.py](../tests/test_conversations.py): `test_concurrent_protected_owner_changes_preserve_one_active_admin` для role/active; [test_runtime_db.py](../tests/test_runtime_db.py): `test_administrative_handlers_share_global_lock_before_user_rows` |
| IR-06, P1 | `request_action` и dispatch повторно проверяют актуальную доступность действия | [test_orders_db.py](../tests/test_orders_db.py): `test_capability_revoked_after_order_card_blocks_action_request`; [test_worker_db.py](../tests/test_worker_db.py): `test_capability_revoked_after_action_ready_blocks_provider_write`. Оба параметризованы cancel/refill: **4 PostgreSQL-теста PASS за 1.74 с** в отдельном прогоне лидера. |
| IR-07, P1 | Due-порядок по `next_poll_at`; следующая попытка назначается каждому выбранному ID до HTTP, ошибки сохраняются | [test_worker_db.py](../tests/test_worker_db.py): `test_hundred_per_id_status_errors_do_not_starve_next_due_order` |
| IR-08, P2 | `consent.operation_ids` задаёт текущее поколение; сверка и resume проверяют его состав/fingerprint, UNKNOWN исключает продолжение | [test_reconciliation_db.py](../tests/test_reconciliation_db.py): `test_stop_refresh_reconfirm_uses_only_current_generation`; [test_worker_db.py](../tests/test_worker_db.py): `test_balance_refresh_cannot_resume_batch_with_invalid_consent`, `test_risk_released_unknown_still_prevents_automatic_batch_resume` |
| IR-09, P2 | `document_b64` удаляется при SENT/FAILED/SKIPPED, сохраняется только для допустимого retry; oversize отклоняется до enqueue | [test_runtime_db.py](../tests/test_runtime_db.py): `test_callback_and_document_use_their_telegram_delivery_methods`, `test_document_data_survives_retry_and_is_erased_on_terminal_failure`, `test_revoked_admin_export_is_skipped_before_http`; [test_conversations.py](../tests/test_conversations.py): `test_export_above_10mib_is_rejected_before_outbox_enqueue` |

## Журнал исходных находок

Сценарии ниже описывают поведение до исправления. Формулировки «требуется» сохраняют критерий закрытия; актуальный статус указан в конце каждой находки.

### IR-01 — P0: ключ не был связан с устойчивой идентичностью аккаунта

Места: `ProviderAccount`, `bootstrap`, `build_registry`, все чтения и изменяющие вызовы `Dispatcher`.

При первичном просмотре аккаунт идентифицировался только названием провайдера; текущий env-ключ подключался к той же записи без проверки account identity/credential version. Замена ключа на ключ другого аккаунта сохраняла локальные ID, версии, старые намерения и внешние номера.

Сценарий: сохранить READY для аккаунта A; заменить ключ на аккаунт B той же панели с тем же каталогом/валютой; запустить бот. Старое согласие может купить через B. Вызов cancel/refill/status старого внешнего номера A может обратиться к совпадающему номеру на B.

Требуется: отдельный несекретный account reference, связь текущего ключа с проверенным аккаунтом, запрет HTTP при неподтверждённой смене, новая identity для другого аккаунта. Ротация ключа того же аккаунта требует явного проверенного решения; старые заказы не переезжают автоматически. Сам ключ в БД/аудит не сохраняется.

Регрессия: fake-аккаунты A/B с пересекающимися внешними номерами; смена account reference и ключа; отсутствие чтения/отправки до разрешения правильной identity; сохранение старой истории.

Статус: **PASS_LOCAL**. Проверены `credential_matches`, `AccountService.rebind_same_account`, bootstrap и guard worker: несовпадающий reference/ключ не допускает HTTP; ротация того же аккаунта требует причины и отдельного подтверждения, меняет версию и сбрасывает проверку подключения. Регрессии из таблицы входят в итоговые 607 PASS. Реальная принадлежность ключа аккаунту остаётся внешним доказательством. Основание: архитектура §8, R02/R12/R21, TC10/TC24.

### IR-02 — P1: обновление предпросмотра меняло расчёт без полного обновления контекста

Места: `OrderService.refresh_draft`, `OrderService.refresh_batch`, `create_draft`.

Обновлялись цена/схема/тип, но оставались прежними `order.currency` и часть snapshot: единица цены, название, внешний service ID, capability flags, время наблюдения. При этом использовалась новая единица расчёта. Дополнительно refresh не повторял ограничения `create_draft`: список подтверждённых единиц, отказ от неизвестной стоимости обычной услуги и `parse_money`.

Реальное воспроизведение: исходная услуга USD/per_1000, rate=10, quantity=1000; изменить услугу на EUR/per_unit и увеличить версию; обновить черновик. Результат до исправления:

```text
refreshed_currency= USD snapshot_model= per_1000 estimate= 10000.000000000000
```

Усиленный сценарий: обычной услуге установить неподтверждённую/несовместимую модель цены; refresh получал `estimate=None` и устанавливал `uncapped=True`. Последующее UNCAPPED approval могло превратить это в нулевой резерв, хотя подписка не была подтверждена. Расчёт с точностью свыше NUMERIC scale мог пройти refresh без явного отказа и округлиться в БД.

Требуется единый канонический расчёт/валидация snapshot для create и обоих refresh, включая валюту и все поля согласия; неизвестная цена обычной услуги блокирует запуск. Смена валюты/unit/схемы должна давать корректный новый предпросмотр.

Регрессии: валюта и единица меняются вместе; неизвестная единица; None rate обычной услуги; невыразимая денежная точность; аналогичные случаи пакета.

Статус: **PASS_LOCAL**. Общий `quote` используется при create и обоих refresh, проверяет единицу/точность и допускает UNCAPPED только для подтверждённой схемы подписки. Изолированный PostgreSQL-прогон подтвердил смену USD/per_1000 → EUR/per_unit, отказ для `unconfirmed` и отказ при 15 дробных знаках. Регрессии итогового suite дополнительно охватывают order/batch, смену контекста и обязательное approval подписки, включая ADMIN. Основание: R04/R10/R12/R24, TC05/TC06/TC11/TC31.

### IR-03 — P1: отчёт выбирал период по времени обнаружения

Места: `report_rows`, `Conversation.report_period`, `report_show`.

Отбор `start/end` выполнялся по `FinancialEntry.created_at`, хотя экономический месяц хранится отдельно. Поздно обнаруженный расход отсутствовал в отчёте своего месяца и попадал в следующий.

Реальное воспроизведение: CHARGE=12 EUR, `economic_month=2027-01`, `economic_at=2027-01-31`, `created_at=2027-02-02`. Результат до исправления:

```text
January report rows= 0 February report rows= 1 economic_month= 2027-01
```

Дополнительно стандартный итог суммировал BOT и EXTERNAL вместе; выбор фильтра происхождения позволял разделить их вручную, но контрольный F3 требует отдельного внешнего итога. Для сумм с доказанным месяцем без точной даты нельзя выдумать день внутри произвольного диапазона; неполноту нужно показывать отдельно.

Требуется отчёт по экономической дате/месяцу с явным отделением неподтверждённого периода и времени признания; отдельные BOT/EXTERNAL итоги; одинаковая семантика экрана и CSV/XLSX.

Регрессии: поздний charge; уточнение месяца уже сохранённой суммы; граница часового пояса; refund старого заказа; F3; month-only evidence при частичном диапазоне месяца.

Статус: **PASS_LOCAL**. Исправлен экономический отбор и добавлены `recognized_at`/`date_precision`. Тесты `tests/test_operations_cli_db.py` подтверждают январский charge с февральским временем признания: он входит в январь и отсутствует в феврале; BOT/EXTERNAL сохраняют отдельное происхождение и суммы. `Finance.allocate` переносит один первоначально нераспределённый факт в январский отчёт без второго CHARGE и изменения времени признания; резерв становится SETTLED. Полная экранная/operator-приёмка F3/F7/F8 этим узким набором не объявляется. Основание: D-009/D-019, R10/R20, TC35, F3/F7/F8.

### IR-04 — P1: restore quarantine не охватывал старые ожидающие намерения

Место: `freeze_restored`.

Замораживались только READY/SENDING. Архив мог содержать AWAITING_APPROVAL, AWAITING_CONFIRMATION или DRAFT, которые исходный экземпляр подтвердил и отправил уже после backup. После восстановления старое согласование/предпросмотр оставалось пригодным для новой отправки при выключении recovery mode.

Сценарий: backup с AWAITING_APPROVAL → исходный экземпляр одобрил и отправил заказ → потеря локального состояния → restore/freeze → выключение recovery mode → одобрение архивного запроса. Без дополнительного барьера возможна повторная покупка.

Требуется quarantine/restore-generation gate для всех архивных изменяемых намерений и согласований, а не только готовой очереди. Новое человеческое подтверждение должно явно проходить восстановление/сверку, не оживлять старую условную заявку.

Регрессия: приведённый сценарий с fake-провайдером; ноль add до индивидуальной сверки; история принятого заказа не теряется; повтор freeze идемпотентен.

Статус: **PASS_LOCAL**. Шесть случаев в `tests/test_operations_cli_db.py` покрывают DRAFT, AWAITING_APPROVAL, AWAITING_CONFIRMATION, NEEDS_CONFIRMATION, READY и SENDING: approvals истекают, Dialog удаляется, повторный freeze идемпотентен; normal mode не позволяет confirm/refresh/dispatch архивного намерения. Число финансовых фактов/attempts и полные значения/состояния резервов сохраняются. Отдельный настоящий schema/dump/restore drill указан в [приёмке](acceptance.md); реальное принятие заказа панелью после backup этим локальным тестом не имитируется. Основание: R21/R22, TC20/TC42/TC43, матрица аварийных точек.

### IR-05 — P1: защита последнего владельца имела конкурентную щель

Место: `Conversation.protect_owner`, `user_change`, блокировка пользователя в inbox.

Проверка считала других активных защищённых ADMIN, но не сериализовала изменение всего множества владельцев. Два защищённых ADMIN могли одновременно отключить/понизить сами себя: каждый держит собственную строку, видит второго активным, затем оба commit оставляют ноль владельцев.

Требуется общая блокировка изменения owner-set или эквивалентная транзакционная защита с согласованным порядком блокировок. Следует учесть, что inbox уже блокирует actor до handler.

Регрессия: настоящая PostgreSQL, барьер между чтением проверки и изменением, конкурентные self-revoke/self-demote. После обоих commit/rollback остаётся хотя бы один защищённый активный ADMIN.

Статус: **PASS_LOCAL**. Общая `ADMIN_USERS_LOCK` берётся до actor/user row locks, включая inbox и административные handler-пути. Конкурентные self-demote/self-disable представлены отдельной PostgreSQL-регрессией; порядок блокировки runtime проверяется отдельно. Основание: R01, TC03.

### IR-06 — P1: старое подтверждение cancel/refill обходило изменение capability

Места: `request_action`, dispatch для действий, callback `acd`.

Приложение проверяло `order.snapshot[action]` на момент покупки, а не актуальную поддержку действия. Worker выполнял проверки услуги только для add. Старый callback проверял версию заказа, которая могла не измениться при отключении cancel/refill услуги.

Сценарий: открыть подтверждение cancel; обновить каталог и установить `cancel=False`; нажать старое подтверждение. Кнопка в новой карточке скрыта, но прежнее подтверждение ещё могло создать и отправить операцию.

Требуется повторная проверка текущей подтверждённой capability и в application, и при READY→SENDING. Для внешнего заказа без локальной услуги нужна отдельная доказанная capability, а не автоматическое разрешение.

Регрессия: отключить действие между открытием карточки и подтверждением, затем между READY и dispatch; в обоих случаях ноль изменяющих HTTP-запросов.

Статус: **PASS_LOCAL**. В `request_action` проверяются актуальная доступность услуги/действия и исходное подтверждение; в dispatch дополнительно проверяются active/available и текущая account capability. При несовпадении операция инвалидируется до изменяющего HTTP. Две параметризованные cancel/refill-регрессии из таблицы проверяют отказ создать действие после отзыва capability и инвалидирование уже READY-действия без нового Attempt/вызова провайдера. Отдельный прогон лидера: **4 passed за 1.74 с**. Основание: R12/R16, TC24.

### IR-07 — P1: ошибки первых 100 статусов могли навсегда задержать следующие заказы

Место: `Dispatcher.poll_orders`.

Выборка брала 100 старейших due-заказов по created_at. Для отсутствующего/ошибочного ответа одного ID выполнялся continue до изменения next_poll_at. Сто постоянно ошибающихся старых ID заполняли каждую следующую выборку, не оставляя места более новым заказам. Их статусы/charge не обнаруживались, резервы не закрывались.

Требуется fair ordering по времени следующей попытки, фиксирование ошибки чтения и ограниченный backoff для каждого выбранного ID. Плановая частота терминального fulfillment должна отличаться от финансовой сверки; история не должна бесконечно занимать обычную очередь активных статусов.

Регрессия: 101 заказ, первые 100 получают индивидуальные ошибки; на следующем допустимом цикле 101-й читается и может финансово завершиться. Проверить также общую ошибку ответа/timeout и терминальные заказы с незавершёнными деньгами.

Статус: **PASS_LOCAL**. Выборка упорядочена по `next_poll_at`, затем created_at/id; следующая попытка назначается всем выбранным ID до HTTP, индивидуальные ошибки сохраняются как наблюдения. Регрессия со 101 заказом проверяет, что после ошибок первых 100 следующий цикл читает 101-й; размер вызова не превышает 100. Основание: архитектура §9, R07/R21/R23/R26, TC22/TC39/TC46.

### IR-08 — P2: fingerprint пакета смешивал поколения подтверждений

Места: `refresh_batch`, `confirm_batch`, `Reconciliation._resolve_batch_pause`, `_batch_consent_reason`, `resume_batches`.

Refresh сохранял SUPERSEDED add-операции. Новое подтверждение хешировало только новые операции, а сверка UNKNOWN собирала все исторические add-операции пакета и хешировала их вместе. После stop → refresh → confirm свежий пакет мог получить ложный COMPOSITION_CHANGED при разрешении UNKNOWN и лишиться обещанного авто-продолжения. В resume проверка полного подтверждённого состава отсутствовала.

Требуется хранить неизменяемый набор operation IDs/поколение подтверждения в consent пакета и использовать один набор для hash, сверки, resume и очереди. Старые принятые/отказанные/UNKNOWN никогда не становятся NEVER_SENT.

Регрессия: пакет из двух строк → confirm → stop → refresh → confirm → первая строка UNKNOWN → подтверждённый отказ → свежее чтение подключения. Вторая NEVER_SENT продолжается при актуальном согласии, первая не повторяется.

Статус: **PASS_LOCAL**. Состав текущего поколения хранится в `batch.consent.operation_ids`; сверка и resume используют эти ID и проверяют fingerprint. Исторические SUPERSEDED не попадают в новый состав, UNKNOWN/SENDING блокируют автоматическое продолжение. Имеются регрессии stop → refresh → confirm → UNKNOWN → сверка и запрета resume после risk-release. Основание: D-023, R08/R12/R21, TC31.

### IR-09 — P2: bytes выгрузки оставались в outbox после доставки

Место: `send_one`, создание экспортного outbox.

После SENT/FAILED/SKIPPED `document_b64` оставался в JSONB payload. Экспорт становился постоянной копией финансового файла, хотя TC36 требует очистить файл после доставки/ошибки. Oversize-выгрузка могла сохраниться в очереди и позднее завершиться ошибкой доставки без готового файла.

Требуется удалять bytes при терминальном результате доставки, сохраняя безопасные метаданные; размер проверять до постановки в outbox и давать пользователю пригодный путь сужения/разбиения выгрузки.

Регрессии: успешная отправка, постоянная Telegram-ошибка, отзыв ADMIN до доставки, превышение лимита размера; bytes отсутствуют после terminal state.

Статус: **PASS_LOCAL**. `send_one` удаляет `document_b64` при SENT/FAILED/SKIPPED, включая отзыв ADMIN и исчерпание попыток; retry сохраняет документ. Размер проверяется до enqueue. Существующие регрессии проверяют успешную доставку, retry → terminal failure, отзыв прав и oversize. Основание: R20/R25, TC36/TC38.

## Внутренний разрыв §8/TC41/TC45: история, аудит и ограничения БД

При исходном просмотре отсутствовали отдельный неизменяемый журнал переходов заказа и обязательные outcome/correlation_id аудита; ограничения БД не покрывали ряд версий, состояний и финансовых литералов. Это внутренний дефект реализации, а не внешний gate аккаунта.

Критерий исправления: INSERT заказа и реальная смена state фиксируются атомарно даже через прямой SQL; rollback не оставляет событий. Audit содержит outcome/correlation_id, UI и результат провайдера имеют прослеживаемый безопасный контекст. UPDATE/DELETE/TRUNCATE журналов отвергаются; некорректные версии, fencing и финансовые значения отвергаются БД. Миграция устанавливает те же ограничения/trigger, а dump/restore сохраняет историю и запреты.

Статус: **PASS_LOCAL**. Добавлены `OrderEvent` и обязательные поля Audit в [models.py](../app/infra/db/models.py), 15 DDL-выражений в [integrity.py](../app/infra/db/integrity.py), замороженный DDL в [0001_initial.py](../migrations/versions/0001_initial.py) и transaction advisory lock migrator в [env.py](../migrations/env.py). CHECK проверяют версии/fencing, непустой workflow-state, financial kind/allocation и reservation state. Контекст actor/correlation передаётся UI → outbox, OrderService, ручной сверкой/финансовой проверкой и dispatch/result.

Локальные доказательства:

- [test_db_integrity.py](../tests/test_db_integrity.py): автоматическая история INSERT/state-change, прямой SQL/no-op/rollback, запрет UPDATE/DELETE/TRUNCATE обоих журналов, обязательные audit metadata, неверные версии/финансовые литералы/пустые состояния, schema-local/idempotent/reversible DDL — **29 PostgreSQL-тестов PASS** по отдельному прогону лидера.
- [test_traceability_db.py](../tests/test_traceability_db.py): `test_denial_is_audited_without_raw_payload_and_shares_reply_trace`, `test_real_ui_confirmation_records_actor_and_update_trace_in_history`, `test_provider_result_and_state_history_share_persisted_operation_trace` — ещё **3 PostgreSQL-теста PASS**, всего **32** целевых теста. Отдельный финансовый набор — **45 PASS**; эти числа не прибавляются к полному suite как независимые тесты.
- [Schema/recovery evidence](../deploy/evidence/final-integration-20261207.json): `status=PASS`, schema 0001 и zero-diff; два ожидавших advisory lock migrator завершились с кодами 0/0, сохранив одну revision `0001`; шесть исходных и шесть восстановленных UPDATE/DELETE/TRUNCATE probes заблокированы; `immutable_history_preserved=true`, повторный freeze не добавляет событий. Это локальный drill на синтетических данных.

Открытого дефекта этого внутреннего разрыва по текущему коду и проверкам не зафиксировано. Все 32 integrity/traceability-теста входят в итоговые **607 PASS**; миграция и восстановление дополнительно проверены локальным drill. Общая production/live-приёмка остаётся отдельной внешней границей.

## Остальные доказательства и границы

Матрица R01–R26, финансовые контракты, schema/migration/recovery evidence и эксплуатационные пределы собраны в [docs/acceptance.md](acceptance.md). Этот журнал не заменяет их новым общим ревью. Текущий статус этих областей нужно брать из приёмки, а не из первоначальных заметок периода интеграции.

В рамках добавленного узкого набора также проверен `inspect_database(require_runtime=True)`: отсутствующий heartbeat нужного bot identity или возраст старше 120 секунд даёт unhealthy, возраст 120 секунд/свежий — healthy. Heartbeat другого бота не подменяет проверку. Стандартный database-only health остаётся отдельной диагностикой.

## Настоящие внешние gates

Следующее требует внешнего входа/контролируемой проверки и не должно маскироваться синтетическим PASS:

- реальные доступ/валюта/unit/rounding каждого из четырёх аккаунтов;
- фактическая схема SOC-PROOF 1360 и доступные типы услуг конкретного аккаунта;
- подтверждённые денежные контракты charge/refund и будущих расходов подписок, включая даты/детей/связи;
- история через официальный API: наличие метода, доступ аккаунта, страницы и источники; отсутствие публичной docs не доказывает отсутствие API;
- реальные rate limits и возможность сверить потерянный add без внешнего номера;
- согласованные контролируемые add/cancel/refill, конкретные цели и предел расходов;
- VPS, исходящий доступ, наблюдаемость, доставка backup-alert, восстановление и измерения производительности на согласованной среде.

Account-binding guard, refresh, отчёты, restore quarantine, защита владельца и справедливая очередь исправлены в локальном коде и имеют регрессии. Отсутствие API-ключей не подменяет локальные проверки; локальные проверки не подтверждают фактический контракт аккаунта. Общая production/live-приёмка остаётся **BLOCKED** согласно [приёмке](acceptance.md).

## Граница доказательств

В рамках этого просмотра выполнены два изолированных PostgreSQL-воспроизведения IR-02/IR-03, приведённые выше, затем три проверки исправленного refresh из IR-02. Дополнительно создан `tests/test_operations_cli_db.py`; свежий прогон на локальной PostgreSQL:

```text
.venv/bin/python -m pytest -q tests/test_operations_cli_db.py
12 passed in 1.81s
.venv/bin/ruff check tests/test_operations_cli_db.py
All checks passed!
```

Набор охватывает отчёты/позднюю аллокацию (2), восстановленные состояния (6) и runtime heartbeat (4); fixture создаёт/удаляет отдельную схему PostgreSQL на каждый случай. CLI получает настоящую test session factory; подменён только принадлежащий CLI engine/dispose wrapper, чтобы он не закрывал engine fixture. Бизнес-сценарии и SQL-запросы не подменены. Провайдер в проверке запрещён и не вызывается.

Финальная сверка остальных исправлений выполнена чтением известных переходов и существующих регрессий, перечисленных выше. Она не является отдельным выполненным конкурентным/e2e-прогоном. Четыре точечные IR-06-регрессии и 32 integrity/traceability-проверки выполнены лидером отдельно; они не обозначены как новый полный suite.

Итоговый прогон после последней интеграции завершён лидером: **607 passed за 108.77 с, без failures/errors/skips**; длительность JUnit в [verification-results.json](verification-results.json) — 108.759 с. Дополнительно **8 backup unittest PASS**, **Ruff check/format PASS**, **mypy приложения (43 файла) PASS**, **compileall PASS**, **offline Alembic upgrade PASS**. Проверенный образ: `sha256:5b9af6be13845d17e9b8b0818ba18defa7f014f0c7a2f0090a5fd393ff56d33e`; тот же образ указан в [финальном drill](../deploy/evidence/final-integration-20261207.json).

Обсуждённые внутренние дефекты закрыты локальными доказательствами. Общая [production/live-приёмка](acceptance.md) остаётся **BLOCKED**: `production_deployed=false`, `live_telegram_verified=false`, `live_provider_verified=false`. Локальный suite не снимает перечисленные внешние gates и не означает production/live PASS по R01–R26.
