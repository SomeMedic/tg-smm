# Telegram: установленные навыки, возможности и применение

Проверено 2026-12-08. Три выбранных навыка уже установлены глобально для пользователя Codex; свежий `skills/list` с `forceReload:true` подтвердил для каждого `scope=user`, `enabled=true` из проекта `/Users/somemedic/Work/tg-smm` и независимого `/private/tmp`. Повторно прочитаны все три установленных `SKILL.md` и MIT LICENSE; тексты `SKILL.md` побайтно совпадают с проверенными исходниками указанных commits. В этом проходе изменён только данный отчёт: глобальные навыки не редактировались и не переустанавливались; `.env`, live API и Docker не использовались.

## Рекомендация

Выбран **telegram-bot-ui**, автор hlibsuslov, версия 3.3.0, лицензия MIT. Это наиболее подходящий из четырёх изученных кандидатов для полной переработки существующего бота: тексты, карта экранов, inline-навигация, формы, обратная связь, ограничения SDK, разрешения, деградация интерфейса и проверка полезности каждого эффекта.

Установлен из следующего закреплённого исходника (команда сохранена для воспроизводимости, повторно запускать её сейчас не требуется):

```sh
python3 /Users/somemedic/.codex/skills/.system/skill-installer/scripts/install-skill-from-github.py \
  --repo hlibsuslov/telegram-bot-ui \
  --ref ef3931e2eeb7f6633d7667c79fc79b3dbed5d7a7 \
  --path skills/telegram-bot-ui
```

Установленный путь: `/Users/somemedic/.codex/skills/telegram-bot-ui/SKILL.md`. MIT LICENSE сохранена рядом и прочитана. Проверена не только запись файлов, но и фактическое обнаружение Codex из двух рабочих каталогов.

## Сравнение исходников

| Кандидат | Проверенная версия | Вывод |
|---|---|---|
| [hlibsuslov/telegram-bot-ui](https://github.com/hlibsuslov/telegram-bot-ui/tree/ef3931e2eeb7f6633d7667c79fc79b3dbed5d7a7/skills/telegram-bot-ui) | `ef3931e2eeb7f6633d7667c79fc79b3dbed5d7a7`, 2026-12-03, v3.3.0, MIT | Основной выбор. Каталог Bot API 10.5, SDK-agnostic, полезные offline validators и конкретные playbooks. |
| [ganiyevuz/telegram-richtext](https://github.com/ganiyevuz/telegram-richtext/tree/07df47a546dec76aef451d5663f2ae2e2d6f6c5b/skills/telegram-rich-messages) | `07df47a546dec76aef451d5663f2ae2e2d6f6c5b`, 2026-07-02, MIT | Хороший узкий справочник rich-сообщений. Дублирует выбранный навык и фиксирует API10.1: например, правило URL-only media устарело после10.2. Вторую глобальную установку не рекомендую. |
| [orihomie/aiobot-skill](https://github.com/orihomie/aiobot-skill/tree/9104147e5f817685b46a8e7eb7ccdd3498d8219d) | `9104147e5f817685b46a8e7eb7ccdd3498d8219d`, 2026-04-17, v0.3.0 | Есть полезные UX схемы, но тесно связан с aiogram-dialog; reference implementation ошибочно запрещает валидные aiogram3 `router.message.register` и `bot.send_message`. LICENSE по стандартному пути не найден. Не устанавливать глобально. |
| [TerminalSkills/skills](https://github.com/TerminalSkills/skills/blob/42289059901710441bfa8081c08c3a9f36b93f9c/skills/telegram-bot-builder/SKILL.md) | `42289059901710441bfa8081c08c3a9f36b93f9c`, 2026-11-07, Apache2.0 | Уместен для старта общего бота, в основном grammY/Telegraf/PTB. Для существующего aiogram проекта менее конкретен. |

Прочитаны SKILL.md, лицензии доступных репозиториев и релевантные reference/command файлы. У основного кандидата дополнительно проверены `commands/improve.md`, `references/floor.md`, navigation, inline keyboards, feedback, streaming, testing и redesign orchestration. Выбор основан на содержимом, не на звёздах или заявлениях агрегаторов.

## Безопасность и границы применения

В прочитанных инструкциях и проверенных CLI путях основного навыка не обнаружены команды извлечения/отправки секретов. Это ограниченный обзор, не аудит всего большого репозитория.

`tgui.py context` без `--refresh` и клавиатурные валидаторы работают локально. `style_profile.py` явно исключает `.env*`, credential/key/certificate файлы и зависимости. У навыка есть другие, потенциально сетевые/публикующие команды (`post`, `emoji`, `sync`, agent bridge, MCP): **глобальная установка не является разрешением их запускать**. Для этой задачи они не нужны. Никакие MCP-серверы или hooks автоматически устанавливать не требуется.

Навык предлагает дополнительные voice/structure approvals. В этом проекте пользователь уже явно поручил полную переработку и делегировал технические решения; это основание продолжать локальную реализацию без повторного согласования обычных правок. Платные операции, смена бизнес-правил и реальные заказы этим обзором не разрешаются. Существующие callback_data сохраняются: старые сообщения должны отвечать.

## Что подтверждено официальными источниками

На дату проверки официальный Telegram API —10.5, aiogram —3.34.0. В `uv.lock` проекта уже3.34.0; локальный импорт подтвердил наличие `send_rich_message`, обоих draft-методов, `InlineKeyboardButton.style/disabled`, `SendMessage.message_effect_id`, `EditMessageText.rich_message`.

- Для переходов Telegram рекомендует редактировать сообщение/клавиатуру; callback требует `answerCallbackQuery`. [Bot Features](https://core.telegram.org/bots/features#inline-keyboards), [CallbackQuery](https://core.telegram.org/bots/api#callbackquery).
- Inline кнопки поддерживают `primary`, `success`, `danger`; callback_data ограничен64байтами. Для custom emoji нужна соответствующая eligibility; обычные emoji/подписи остаются рабочей базой. [InlineKeyboardButton](https://core.telegram.org/bots/api#inlinekeyboardbutton).
- Обычное сообщение не предоставляет CSS-переходы. Draft с постоянным draft_id анимирует изменения, живёт около30секунд и требует финального сообщения. Это подходит генерации, а не бесконечному декоративному редактированию. [sendMessageDraft](https://core.telegram.org/bots/api#sendmessagedraft).
- `message_effect_id` доступен в личных чатах, но это не настройка анимации исчезновения; произвольные эффекты удаления ботом не задаются. [sendMessage](https://core.telegram.org/bots/api#sendmessage).

## Применение в этом боте

1. Один основной изменяемый экран для переходов; новые сообщения — подтверждённые операции, уведомления и файлы, которые стоит сохранить.
2. Быстрый callback ack, понятный заголовок, путь назад/домой, согласованная пагинация и сохранение контекста.
3. Короткие формы: этап, уже введённые значения, пример формата, возврат, отмена, отдельное подтверждение суммы и валюты.
4. Одна главная кнопка, смысловые стили; цвет дополняет текст, а не заменяет его. Финансовое подтверждение нельзя маскировать декоративным переходом.
5. Реальные этапы загрузки/импорта/отправки; throttling, обработка429 и отсутствующего/неизменённого сообщения. Никаких выдуманных процентов и кадровых циклов.
6. Спокойные уведомления с кнопкой заказа/пакета; ошибки объясняют сохранённое состояние и следующий шаг. Кнопки повторной отправки не обходят серверные locks/rights/idempotency.
7. Отдельно проверять транспорт SDK и реальные клиенты. JSON preview и офлайн validators не доказывают качество рендера Android/iOS/Desktop/Web.

## Проведённая проверка инструмента

Из проверенного архива запущен `tgui.py check keyboard` на двух синтетических JSON без сети и токена:

- корректная private-клавиатура из2кнопок: exit0,0предупреждений;
- клавиатура с двумя action-полями, `style=purple`, callback65байт: exit1, все3ошибки распознаны.

Проект не является Git checkout, поэтому `tgui.py check changed` не сможет выбрать файлы: использовать явные JSON payload fixtures и проектные pytest/lint/typecheck, не создавать Git репозиторий ради валидатора.

Глобальная установка и discovery уже подтверждены отдельно ниже. В ходе исследования навыков не выполнялись live Bot API отправка или визуальный прогон клиентов; архивы и синтетические fixtures лежат в `/tmp/tg-smm-skills-review`. Статус общей проверки бота отражается в `docs/full-qa-20261208.md`, а не выводится из установки навыков.


## Engineering: дополнительные навыки разработки и проверки

Отдельный подбор после запроса пользователя установить ещё навыки разработки. Оба дополнения установлены; их пользовательская область и включённое состояние подтверждены свежим Codex discovery.

### 1. telegram-bot-api-docs — доставка обновлений и эксплуатация

Источник: [kirniy/telegram-bot-api-docs-skill](https://github.com/kirniy/telegram-bot-api-docs-skill/tree/aa94c97f4f016c2456ef7ad03444906664c96b6c). Проверен commit `aa94c97f4f016c2456ef7ad03444906664c96b6c`, 2026-09-01, MIT. Локальный корень:

`/tmp/tg-smm-skills-review/telegram-bot-api-docs-skill/kirniy-telegram-bot-api-docs-skill-aa94c97`

В корне находятся `SKILL.md`, `LICENSE`, `references/implementation.md`, `references/security-production.md`, `scripts/check_latest.py`, `scripts/validate.py`, tests и discovery metadata. Прочитаны основной файл, обе engineering references, LICENSE, оба скрипта и unit tests. Другие references относятся к rich messages/API snapshot; не являются основанием engineering-рекомендации.

```sh
python3 /Users/somemedic/.codex/skills/.system/skill-installer/scripts/install-skill-from-github.py \
  --repo kirniy/telegram-bot-api-docs-skill \
  --ref aa94c97f4f016c2456ef7ad03444906664c96b6c \
  --path . --name telegram-bot-api-docs
```

`--path .` корректен при явном `--name`: путь прошёл проверку skill-installer и использован при завершённой установке. Установленный SKILL: `/Users/somemedic/.codex/skills/telegram-bot-api-docs/SKILL.md`; MIT LICENSE присутствует рядом и прочитана.

Навык дополняет UI инженерной дисциплиной: единственный polling consumer, взаимное исключение polling/webhooks, update deduplication и осознанное подтверждение offset после надёжного сохранения работы; ограниченные retries, `retry_after`, idempotency, изоляция poison updates; проверка webhook secret до тяжёлого разбора; callback как недоверенный ввод и серверная авторизация; redaction токенов, валидация файлов; отдельная проверка перезапуска и повторной доставки. Это применимо к существующему aiogram3, не требует смены библиотеки или Mini App.

Ограничение: bundled snapshot — API10.3. Навык прямо указывает сверяться с live официальным API и установленным wrapper и отдавать им приоритет. На дату исследования официальный API10.5, SDK проекта3.34.0. Snapshot не использовать как исчерпывающий текущий каталог. Telegram подтверждает способ offset и ограничения polling в [getUpdates](https://core.telegram.org/bots/api#getupdates), aiogram отдельно указывает один polling-процесс на токен в [long polling](https://docs.aiogram.dev/en/latest/dispatcher/long_polling.html). Факт успешной обработки Bot API запроса и надёжность локальной бизнес-операции проверяются отдельно.

Проверка:

- `python3 scripts/validate.py` — exit0, проверены metadata/структура/внутренние ссылки.
- `python3 -m unittest discover -s tests -v` — **4 passed**: версия, дата до/после версии, отсутствие даты, отсутствие версии.
- `check_latest.py` содержит только GET официального `https://core.telegram.org/bots/api`, timeout15s, не читает `.env` или токен и не вызывает live bot API. В этом проходе тестировался локальными HTML fixtures.

### 2. python-testing-patterns — регрессии, async fixtures и отказные сценарии

Источник: [wshobson/agents](https://github.com/wshobson/agents/tree/e66c24f24d475dff3d34cc3042038b4003ced44e/plugins/python-development/skills/python-testing-patterns). Проверен commit `e66c24f24d475dff3d34cc3042038b4003ced44e`, 2026-12-02, MIT. Локальный SKILL:

`/tmp/tg-smm-skills-review/python-testing-patterns/plugins/python-development/skills/python-testing-patterns/SKILL.md`

Прочитаны все три файла навыка (`SKILL.md`, `references/details.md`, `references/advanced-patterns.md`) и корневая MIT LICENSE. Навык не содержит исполняемых scripts/hooks, сетевых инструментов или инструкций отправлять секреты.

```sh
python3 /Users/somemedic/.codex/skills/.system/skill-installer/scripts/install-skill-from-github.py \
  --repo wshobson/agents \
  --ref e66c24f24d475dff3d34cc3042038b4003ced44e \
  --path plugins/python-development/skills/python-testing-patterns
```

Установленный SKILL: `/Users/somemedic/.codex/skills/python-testing-patterns/SKILL.md`. MIT LICENSE уже перенесена из корня upstream, присутствует рядом и прочитана; installer сам не переносит её из родительского каталога.

Полезные части для этого проекта: независимые fixtures с cleanup, параметризация неправильного ввода, `unittest.mock` с последовательностями отказ/успех, проверки исчерпания retry и постоянной ошибки, тесты ошибок, async tests, monkeypatch времени/окружения и временные файлы. Нужен для проверки маршрутизации, конкурентных callback, повторов и ошибок панелей; не требует устанавливать перечисленные в примерах дополнительные библиотеки.

Ограничения качества: это общий справочник pytest, не aiogram transport harness. Async fixture с `@pytest.fixture` требует auto-mode; в проекте уже `asyncio_mode="auto"`, поэтому пример совместим. При strict-mode нужен `pytest_asyncio.fixture`, что подтверждает [официальная документация](https://pytest-asyncio.readthedocs.io/en/stable/concepts.html#test-discovery-modes). Не копировать старые CI actions/SQLAlchemy1-style примеры и необязательные Freezegun/Hypothesis/coverage dependencies в проект. Реальные transport/state/DB границы проверяются проектными тестами; простой mock функции не доказывает полноценный путь Telegram.

Проверка: исходный блок async testing из `advanced-patterns.md` извлечён без изменения в `/tmp/tg-smm-skills-review/test_python_testing_patterns_smoke.py`, выполнен Python/pytest проекта с его `pyproject.toml`: **3 passed** (async функция, concurrent gather, async fixture). Path/source validation skill-installer также прошла. Это smoke применимости примеров, не проверка самого приложения.

### Отсеянные engineering кандидаты

- [Aztech-1729/telegram-skills](https://github.com/Aztech-1729/telegram-skills/tree/bcc39991da61a70ecc99854d77ad88993bc426be), commit `bcc39991da61a70ecc99854d77ad88993bc426be`, 2026-12-07: прочитаны `telegram-bot-aiogram/SKILL.md`, `telegram-bot-advanced-features/SKILL.md`, offline starter checks и сведения о лицензии. Содержательно сильные aiogram3/FSM/router/recovery рекомендации, но LICENSE отсутствует и README явно предупреждает, что публичность не определяет разрешение копирования/распространения. Для глобальной установки выбрана MIT альтернатива.
- `async-python-patterns` того же wshobson commit: прочитаны оба файла. Не рекомендован дополнительно: дублирует базовые знания, содержит примеры SQL через f-string, смешивает ограничения concurrency и requests/time, оставляет cancellation cleanup и response lifetime упрощёнными. Для текущей задачи более полезен узкий тестовый навык.

### Подтверждённая установка и применение в проекте

Новые навыки не меняют согласованные бизнес-правила. Конкретное применение в коде: корректная маршрутизация и delivery, ack callback, actor/resource authorization, устойчивое состояние форм, bounded retry с учётом неизвестного исхода side effect, безопасные ошибки и regression scenarios. Пользователь уже разрешил локальную реализацию и полный QA; повторное разрешение на обычные локальные изменения не требуется.

Свежая проверка выполнена через проверенный локальный `/tmp/tg-smm-skill-discovery.py`: отдельный `codex app-server --listen stdio://`, затем `skills/list` с `cwds=["/Users/somemedic/Work/tg-smm", "/private/tmp"]` и `forceReload:true`. В вывод попали только name/path/scope/enabled; токены и settings не выводились. Первое выполнение внутри ограниченного sandbox завершилось до initialize; повторный разрешённый запуск вернул шесть ожидаемых записей — три навыка для каждого cwd. Глобальные файлы не менялись.


| Установленный навык | Закреплённая версия | Discovery из проекта | Discovery из `/private/tmp` |
|---|---|---|---|
| `telegram-bot-ui` | v3.3.0, `ef3931e2eeb7f6633d7667c79fc79b3dbed5d7a7` | `scope=user`, `enabled=true` | `scope=user`, `enabled=true` |
| `telegram-bot-api-docs` | `aa94c97f4f016c2456ef7ad03444906664c96b6c` | `scope=user`, `enabled=true` | `scope=user`, `enabled=true` |
| `python-testing-patterns` | `e66c24f24d475dff3d34cc3042038b4003ced44e` | `scope=user`, `enabled=true` | `scope=user`, `enabled=true` |

Применение отражено в проектных изменениях и проверках, а не только в установленных документах:

| Навык | Конкретное применение | Локальное подтверждение и граница |
|---|---|---|
| `telegram-bot-ui` | Основной интерактивный экран редактируется; сохранённые результаты действий и документы отправляются отдельно. Семантические стили кнопок, один главный CTA, Назад/Главная, этапы форм, предпросмотр суммы, состояния пустого списка и ошибки. | Карта и before/after в `docs/telegram-ui-presentation-20261208.md`; `tests/test_telegram_screen_delivery_db.py` проверяет edit, unchanged, определённый fallback, сетевую неопределённость и отзыв доступа. Наличие этих tests и офлайн payload checks не доказывает визуальный результат на реальном клиенте. |
| `telegram-bot-api-docs` | В `app/runtime.py` сериализация настоящего aiogram Update сохраняет wire aliases (`from`); inbox и следующий offset сохраняются транзакционно, дубликат update не создаёт повторную обработку. Delivery различает успешный edit, определённую невозможность редактирования и временный/неопределённый отказ; чувствительный ответ повторно проверяет права. | Код `persist_updates` проверен через CodeGraph; transport regressions читаются в `tests/test_telegram_screen_delivery_db.py`, проверки прав — в `tests/test_telegram_permissions_db.py`. Это подтверждает реализацию и состав сценариев; актуальный результат их прогона принадлежит центральному QA отчёту. |
| `python-testing-patterns` | Async fixtures, параметризация постоянных/временных ошибок, `AsyncMock`, независимые данные и тестирование ошибок вместо единственной успешной ветки. Для пользовательских путей используется network-free fixture настоящего aiogram wire boundary. | `tests/telegram_testkit.py` использует `BaseSession`, реальные `Update`/методы, multipart preparation и response decoding; каждый шаг проходит durable inbox → обработчик → durable outbox. Проверяется повторная доставка одного Update и однократный callback ack. Дополнительно исходные async-примеры навыка прошли 3/3 в проектном окружении. Fixture не является настоящим Telegram сервером или клиентом. |

### Граница заключения

Для навыков подтверждены происхождение, MIT лицензии, установленные файлы и фактическое глобальное обнаружение. Для локальных инструментов навыков получены результаты: валидный/невалидный keyboard fixtures, validator, 4 checker unit tests и 3 async pytest examples. Исходники проектных сценариев и карта интерфейса показывают, как рекомендации применены.

В этом проходе не запускались PostgreSQL, Docker, настоящие операции панелей или отправка в Telegram; также не выполнялся визуальный прогон Telegram Desktop/Android/iOS/Web. Он **не объявляет полную QA бота завершённой**. Актуальный общий статус, результаты всей regression suite, live проверки и оставшиеся ограничения фиксирует `docs/full-qa-20261208.md`; на момент чтения его статус — «выполняется».
