# Реализация границы API провайдеров

Базовая проверка 2026-12-07 относится к публичным документам и локальным HTTP-фикстурам. Обновление 2026-12-08: авторизованные balance/services успешны у всех четырёх панелей на macOS и в новом Linux-образе: 1xPanel — 7603 услуги, SOC-PROOF — 1394, SMMMain — 689, PRM4U — 1813. Передача SOC-PROOF восстановлена TLS-коннектором с FQDN SNI и проверенным отпечатком сертификата. [Сводка реальных чтений](provider-live-recheck-20261208.json) и [Linux-проверка](provider-live-linux-20261208.json) не содержат ключей или сырых ответов. Покупки/cancel/refill не выполнялись. PASS отдельных чтений не означает проверку всех методов API.

## Источники и пределы проверки

| Адаптер / ключ | Endpoint | Источник и результат обновления |
| --- | --- | --- |
| `OneXPanelAdapter` / `one_x_panel` | `https://1xpanel.com/api/v2` | [Официальная API-страница](https://1xpanel.com/api) прочитана повторно: POST, JSON, базовые и групповые действия. |
| `SocProofAdapter` / `soc_proof` | `https://soc-proof.su/api/v2` | [Официальный источник](https://soc-proof.su/en/api) полностью прочитан после исправления TLS; также получен официальный `/example.txt`, подтверждающий endpoint и форму key/action. Авторизованные balance/services прошли. |
| `SmmMainAdapter` / `smm_main` | `https://smmmain.com/api/v2` | [Официальная API-страница](https://smmmain.com/api) прочитана повторно: POST, JSON, базовые и групповые действия. |
| `Prm4uAdapter` / `prm4u` | `https://prm4u.com/api/v2` | Доступны [официальная русская страница](https://prm4u.com/ru/api) и [связанный официальный репозиторий](https://github.com/prm4u/prm4u-api). Использованы `status/refill/refill_status` с множественными параметрами из таблиц и репозитория. Заголовки сайта всё ещё содержат `multi_*`; перед включением групповых изменений требуется проверка контракта аккаунта. |

Документированные действия: `services`, `balance`, `add`, `status`, `refill`, `refill_status`, `cancel`. Для `status/refill/refill_status` предусмотрены одиночные и групповые параметры; `cancel` использует `orders` также для одного ID. Группы ограничены 100 ID за запрос. Это отражено отдельными параметризованными фикстурами для каждой панели в `tests/test_providers.py`.

Интерфейс aiohttp сверялся с [официальной документацией клиента](https://docs.aiohttp.org/en/stable/client_reference.html). Используется отдельная создаваемая по требованию сессия; `trust_env=False`, `ssl=True`, `allow_redirects=False`, явные `ClientTimeout`.

## Контракт для приложения

Публичные импорты находятся в `app.infra.providers`:

```python
registry = build_registry(settings)
adapter = registry.get("soc_proof")
services = await adapter.services()
balance = await adapter.balance()
submission = await adapter.add(validated_parameters)  # alias: create_order
statuses = await adapter.status(["001", "002"])
refills = await adapter.refill(["001", "002"])
refill_states = await adapter.refill_status(["71", "72"])
cancellations = await adapter.cancel(["001", "002"])
await registry.close()
```

`settings`: `provider_keys: dict[str, str]`, `provider_rps: float`, `provider_timeout: float`. Фабрика создаёт четыре фиксированных адаптера, включая ещё не настроенные; пустой ключ даёт `ProviderError(kind="auth")` до HTTP. Неизвестный ключ реестра отвергается. Один экземпляр адаптера представляет один аккаунт и содержит общий limiter чтений и записей. Межпроцессное владение изменяющей линией и сохранение попытки до отправки принадлежат application/PostgreSQL-слою.

DTO: `ProviderService`, `ProviderBalance`, `Submission`; денежные значения — `Decimal`. `ProviderService.type` сохраняет неизвестный тип. Отсутствующие/некорректные цена и min/max возвращаются как `None`, без нулевой цены или подстановки Default. Перед сохранением проверяются границы DB-полей: service/order ID ≤100, order status ≤64, service type ≤150, currency ≤12; значения не обрезаются. Непредставимые в PostgreSQL NUL/непарные Unicode surrogates в evidence отклоняются. Ошибка отдельного статуса не повреждает соседние строки; некорректный ответ add остаётся неоднозначным исходом. Валюта берётся только из реального ответа balance; ставка каталога не снабжается выдуманной валютой или единицей. JSON-дроби разбираются через `parse_float=Decimal`; в raw JSON Decimal преобразуется в строку для точного хранения.

`services/balance/add` при ошибке поднимают `ProviderError` с `kind`, безопасным `safe_message`, `ambiguous`, необязательным `retry_after`. Тексты сетевых исключений и неизвестных ответов не передаются наружу. `add` не допускает подмену `key/action` и значения float; специфическую схему полей проверяет слой форм.

Групповые методы возвращают словарь исходных ID. В каждой записи сохранён ответ провайдера; индивидуальная ошибка дополнена `error`, `error_kind`, `ambiguous` и при наличии `retry_after`. Ошибка чтения не становится внешним статусом FAILED. Неизвестные строки статуса сохраняются. Ответы для незапрошенных ID отбрасываются; отсутствующие и повторяющиеся записи получают диагностируемую ошибку контракта. Успешные предыдущие chunks сохраняются при последующем сбое. После неоднозначного изменяющего результата дальнейшие chunks получают `error_kind="not_sent"`, `ambiguous=False`, без HTTP.

## Безопасность отправки

- Endpoint проходит точное сравнение с четырьмя фиксированными HTTPS URL; произвольные хосты, порты, userinfo, пути и query запрещены. Секрет передаётся только в form-urlencoded POST к назначенному endpoint.
- Исходные таймауты total/connect/read: 30/5/20 секунд; общий total настраивается. Ответ ограничен 8 MiB. TLS-проверка включена; redirects и использование proxy/netrc из окружения отключены.
- Limiter общий на аккаунт для чтения и записи, default 1 rps. `Retry-After` учитывается для последующих запросов; при отсутствии корректного заголовка HTTP 429 используется задержка 5 секунд. Ни чтение, ни запись автоматически не повторяются внутри транспорта. Application может планировать ограниченный повтор чтений.
- HTTP 429/5xx/redirect, таймаут, разрыв, невалидный/неполный ответ изменяющего запроса имеют `ambiguous=True`. Только распознанные явные отказы классифицируются как однозначные. Сам HTTP-код не доказывает отсутствие внешнего эффекта.
- `asyncio.CancelledError` передаётся вызывающему коду; повторной отправки нет. Application обязан сохранить исходную SENDING-попытку для восстановления и не считать shutdown доказанным отказом.
- Raw evidence редактируется рекурсивно: ключи секрета и точные/plain/urlencoded вхождения текущего ключа заменяются. Неизвестные тексты API не используются как сообщения исключений. Локальные тесты используют узнаваемый фиктивный ключ и проверяют отсутствие его в сохранённом JSON и traceback.

## Неустранённые внешние зависимости

`capabilities` отмечает реализованные actions как `documented`, history/client-idempotency/webhooks как `unconfirmed`. `history()` поднимает `ProviderError(kind="unsupported")` с причиной неподтверждённого контракта; это недоступность операции в приложении, а не утверждение, что провайдер точно не поддерживает историю. Скрейпинга, придуманного history endpoint и скрытого idempotency key нет.

SOC-PROOF 1360 присутствует в загруженном каталоге, но не получает специального mapping в адаптере: дополнительные поля и специальная модель цены должны быть подтверждены аккаунтом или поддержкой. Валюты получены из реальных balance: USD / RUB / USD / USD в порядке панелей таблицы. Единицы цены/округление, финансовая семантика Partial/Refunding и cancel, фактические дополнительные поля форм, частотные лимиты трёх панелей и восстановление потерянного add без внешнего номера ещё не подтверждены. Локальные фикстуры не снимают эти gates.

## Локальная проверка

```text
.venv/bin/python -m pytest -q tests/test_providers.py tests/test_provider_tls.py
84 passed
.venv/bin/ruff check app/infra/providers tests/test_providers.py tests/test_provider_tls.py
All checks passed!
.venv/bin/mypy app/infra/providers
Success: no issues found
```

Покрыты четыре endpoint/action-контракта, single/group формы всех операций, 101+ ID и частичные ответы, остановка после UNKNOWN, Decimal round-trip, редактирование секретов, timeout/429/ошибки JSON/redirect, конечный размер ответа, allowlist, общий limiter, lifecycle сессии, отсутствие незапрошенного retry и честная недоступность history. Все HTTP-сессии подменены; ни один тест не обращается к провайдерам.

## Повторная проверка соединений 8 декабря 2026 года

[Повторная диагностика SOC-PROOF](soc-proof-diagnostics-20261208.md) установила зависимость обрыва от SNI: домен с конечной точкой в TLS ClientHello возвращает полный каталог. aiohttp удаляет эту точку, поэтому отдельный `SocProofConnector` восстанавливает её на уровне соединения. Перед каждым новым соединением выполняется обычное TLS-рукопожатие с проверкой CA и канонического имени; на соединении с FQDN SNI дополнительно проверяется CA и точное совпадение SHA-256 сертификата до передачи HTTP-запроса. Отпечаток обновляется для каждого нового соединения, несовпадение закрывает соединение. URL, HTTP Host, запрет перенаправлений, таймауты, лимит размера и отсутствие повтора покупки сохранены. Новые зависимости не добавлены. Использован узкий внутренний hook aiohttp, поэтому при обновлении зафиксированной версии нужно сохранять регрессионные тесты его порядка проверок. См. [официальный исходный код коннектора](https://docs.aiohttp.org/en/stable/_modules/aiohttp/connector.html) и [проверку отпечатка](https://docs.aiohttp.org/en/stable/client_advanced.html#example-verify-certificate-fingerprint).

[Повторная живая проверка всех четырёх панелей](provider-live-recheck-20261208.json) и [проверка Linux-образа](provider-live-linux-20261208.json): баланс и полные каталоги получены везде. Это проверка подключения и чтения; реальные изменяющие операции пока не проверялись.
