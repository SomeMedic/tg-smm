# Telegram presentation pass · 2026-12-08

Status: implementation prepared; PostgreSQL and live acceptance are coordinated by the root QA run.
Evidence in this pass: installed aiogram 3.34 models, local unit tests, synthetic keyboard checks, and source review. No real Telegram client, paid provider order or actual administrator data was used by this worker.

Artwork follows approved minimalist candidates 11–14, enriched by a few meaningful details: small recognizable objects, precise slate/azure linework, ice-blue fills, a readable coordinate grid and generous negative space. This pass supplies semantic screen keys; image production and rich-message rendering belong to the separate artwork/runtime lane. The complete callback/dialog/state inventory is in [telegram-screen-art-map.md](telegram-screen-art-map.md).

## Two concrete before/after examples

### Home

Before:

```text
Главная
Анна

[Панели] [Мои заказы]
[Мой лимит] [Помощь]
[Мои пакеты]
```

After:

```text
🏠 Главная
Анна

Заказы, пакеты и расходы в одном месте.

[＋ Новый заказ]                         primary
[📋 Мои заказы] [📦 Мои пакеты]
[💳 Мой лимит] [Помощь]
```

An unfinished draft gets its own visible reminder and Resume/Close controls. Administrators get a separate administration entry. Navigating these menus edits the verified existing bot message; it does not create another menu message on each click.

### Order preview

Before:

```text
Заказ abc123
Панель: Рабочая панель
Услуга: Подписчики
Создан: ...
Состояние: Черновик
Выполнение: Нет подтверждённых данных
Внешний номер: Нет подтверждённых данных
Оценка: 10.00 RUB
...
[Подтвердить]
[Изменить] [Отменить черновик]
```

After:

```text
🧾 Предпросмотр заказа abc123
Панель: Рабочая панель
Услуга: Подписчики

Итого к подтверждению: 10.00 RUB
Состояние: Черновик
Создан: ...
...подтверждённые денежные данные, параметры и свежесть...

[Подтвердить]                            success
[Изменить параметры]
[Обновить цену и условия]
[Отменить черновик]
[‹ Назад] [⌂ Главная]
```

The saved confirmation result, local intent cancellation and package stop result are new durable receipts. Opening or refreshing the card later is an ordinary editable screen. Labels distinguish an estimate, a queued request, an accepted provider order and actual completion.

## Screen and state map

| Screens and entries | Practical changes | Art key |
|---|---|---|
| Home, `/start`, `/menu`, resume | One main ordering CTA; drafts visible; role-specific secondary entries | home |
| Panels, account, catalog | Clear entry instruction, service count and current/total page; explicit empty state | catalog |
| Service card | Pricing and limits before long description; one order CTA; capability and freshness preserved | service |
| Order forms | Named step, captured answers, bounded choices, previous field, neutral cancel, safe text splitting | form |
| Order and package previews, cancellation confirmation | Total highlighted; commit above edit/cancel; money and ownership preserved | preview |
| Own/all history and filters | Current/total pages, empty-state recovery, filter menu retains selections; employee filter paginated | orders |
| Group cancel/refill | SQL pagination across all eligible history; separate 100-selected cap; current/total pages | orders |
| Mass input, package card and lists | Format-specific upload title, exclusions and duplicate warning; empty recovery; named composition export | batches |
| Budget and own expenses | Currency/month separated; reserves, real charges and refunds retain separate labels | budget |
| Approvals | Exact amount emphasized; empty state; clear one-off decision and rejection styles; durable decision receipt | approvals |
| Administration, panel/service settings | Distinct administration hierarchy and titled cards; local edit metadata retained through sync | admin |
| Users and access | Titled cards, count/pagination, role/active state and protected owner visible | users |
| Financial reports and balances | Report context, separate currencies and origin, period/filter controls, admin-only delivery | reports |
| Diagnostics, imports, reconciliation, financial review | UNKNOWN operations identified independently of order status; exact operation selection and refill ticket | reconcile |
| Help | Structured flow instructions and retained command semantics | help |
| Queued intent / approval wait | Honest pending state; purchase completion never inferred from queuing | pending |
| Confirmed completion | Existing completed domain status determines art selection | success |
| Invalid input, stale action, rejected access | Escaped explanation, recovery navigation, one callback acknowledgement | error |

## Transport contract

`say(..., art=key)` writes `Outbox.payload.art_key`. Default art comes from an explicit callback/dialog/method map, never from localized text. An empty `art` suppresses a repeated illustration on later parts of a long message. ACK and document payloads do not get artwork metadata.

Only the first direct interactive reply to a callback can carry `edit_message_id`. The source must be a private message in the actor's chat, sent by the configured bot identity. Replies to another recipient, explicitly addressed notifications, documents, callback acknowledgements and `screen=False` receipts never acquire an edit target. Link preview and actual delivery fallback remain runtime responsibilities.

A genuine Rich Message callback does not need source text/caption to qualify. Multipart screens use new messages in order, keep the source cover, place art on their first part and controls on their last, and consume the navigation edit slot so a later reply cannot reorder the result. Closing a saved preview creates a durable receipt only when it actually stops that local order or package intent.

Native `primary`, `success` and `danger` styles are semantic, with one primary per keyboard. Back/Home and dialog cancellation stay neutral. Page indicators use the acknowledged `noop` callback. Existing callback routes remain accepted.

## QA fixes accompanying the pass

- Administrator text replies retain a delivery-time role check, including shared balances and reports. Explicit replies addressed to employees do not inherit an administrator-only restriction merely from their initiator.
- Rejected callbacks enqueue their acknowledgement before access checks and expose no sensitive information.
- Choice labels must be nonempty; 101-choice forms are paginated with absolute choice indices and stale-version checks.
- Group history no longer stops at its newest 100 records; the 100-selected limit remains.
- Local service names/descriptions write the metadata used by catalog synchronization.
- UNKNOWN add/cancel/refill operations have individually reachable reconciliation controls; refill acceptance supplies its own ticket number.
- A technical `draft` operation no longer appears as a refill request in the order card.
- Opening a panel's own history clears any prior administrator all-users scope while retaining that panel.
- Every persisted dialog state has an explicit artwork context; unknown states use an error context rather than administration.
- UNKNOWN cancel/refill operations override completed-order success art. Completed is recognized regardless of provider letter case.
- Group action confirmation uses preview art before submission. The diagnostics history shortcut explicitly includes employees' unknown orders and remains administrator-only.
- Group results use an honest neutral heading and exact registered/not-registered counts. All failures select error art; a partially registered group remains pending, without claiming external completion.

## Validation and boundaries

Six local unit checks passed across this pass and the art coverage review: keyboard structure, neutral navigation, page counters, primary budget, blank choice rejection and lossless HTML/Unicode splitting. The three new files now contain 68 collecting cases (57 presentation, 6 UI edges, 5 permissions). Ruff passes on the owned Python files. Isolated PostgreSQL regressions cover delivery-time permissions, choice/group pagination, local overrides, verified edit targets, durable receipts, callback rejection, artwork mapping and Unicode splitting; their current run result belongs to the central QA report.

`tgui.py check changed` cannot use this directory because it has no Git repository. Specific keyboard/payload validation is used instead. Real image delivery, Telegram rendering on phones and desktop, paid provider lifecycles, and live callback latency require their separately reported acceptance evidence. Telegram owns transition animation; no client fade or disappearance behavior is promised.


Итог центральной проверки 8 декабря: 17 иллюстраций установлены, настоящий `/start` и переходы проверены, полный набор после включения каталога — 851 + 8 тестов. [Общий отчёт](full-qa-20261208.md), [активация всех доступных услуг](catalog-enabled-20261208.md). Упоминания отдельного прогона выше относятся к разделению этапов этой проверки.
