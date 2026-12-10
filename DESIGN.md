# Telegram interface design

## Source of truth

- Status: Active. Refreshed: 2026-12-08.
- Surface: private Telegram chats, administrator and employee roles, Russian.
- Evidence: PLAN.md, docs/requirements-decisions.md, docs/implementation-backlog.md,
  app/application/conversations.py, app/bot/keyboards.py, user feedback on missing
  /start response and request for a complete native Telegram interface redesign.
- Business decisions remain in the requirements ledger. This document governs presentation.

## Brand

Calm, precise and professional. Compact cards, clear headings, restrained emoji as
recognizable navigation landmarks. Monetary amounts, currencies, panel identity,
external order numbers and confirmation status must remain legible. Avoid decorative
ASCII art, fake progress, repeated celebratory animations and developer terminology.

## Product goals

Make repeated ordering, bulk imports, approvals and monitoring quick on a phone.
Keep navigation in a changing message rather than filling the chat with every click.
Keep permanent transaction results and asynchronous notifications available in history.
Success means a user can finish each agreed task, recover from mistakes and see what
was actually submitted. A separate Mini App is outside this native bot redesign.

## Personas and jobs

Employees browse the common catalog, prepare and confirm their own orders, submit
Mass Orders, request approval, monitor results and view their own spending.
Administrators additionally manage access, catalog contracts, currency limits,
approvals, shared balances, reconciliation, reports and diagnostics.

## Information architecture

Home → panels/catalog or orders/batches or spending/help. Administration is a
separate visible entry for administrators. Lists lead to cards, cards lead to
explicit actions. Forms lead to a cost preview and a separate confirmation.
Back returns to the parent; Home is always predictable. Pagination shows a current
page and total. Search results preserve their context. Empty states explain the
next available action. Drafts remain resumable across navigation and restart.

## Design principles

1. One primary action per screen; destructive and financial actions are explicit.
2. Edit the existing bot screen for callback navigation. Acknowledge callbacks.
3. Keep business writes transactional and durable; rendering must not call panels.
4. Preserve established permissions at creation AND delivery of every response.
5. Unknown provider results are visible as unknown and never presented as success.
6. Preserve every agreed function, field, export and administrator workflow.

## Visual language

Telegram owns fonts, layout, themes, colors and transition rendering. Use semantic
HTML headings, short paragraphs, line breaks, compact label/value groups and
inline keyboards. Use native positive/danger button styles where supported,
without relying on color alone. Truncate only button labels, never identifiers or
money in the card. Avoid link previews in operational messages.

Approved artwork direction (2026-12-08): the compact, recognizable technical
vignettes in candidates 11–14, with a few additional meaningful details per image.
Fine slate-blue linework, pale icy faces, small Telegram cyan highlights and a
clearly visible drafting grid preserve the selected engineering character.
Generous negative space and everyday objects make each screen immediately clear.
Seventeen screen/state families receive their own subject. Added details clarify
the subject through folded corners, short ruled rows, small status markers and
construction accents; they must not recreate massive industrial architecture.
The earlier exploration remains in docs/telegram-ui/concepts for traceability.
ImageGen produces original raster assets; no invented words, totals or controls
are drawn into them. Images sit above the full accessible text in native Rich
Messages, preserving long financial cards. Final bundled images live in
app/bot/assets; their prompt set and mapping live in docs/telegram-ui.

Motion: callback feedback and atomic screen edits provide responsiveness. Do not
simulate loading by repeatedly editing frames or claim control over client fade
animations. No purchased Premium assets, custom emoji, or decorative messages are
required. Use genuine, supported progress states for long running batches.

## Components

Reuse Conversation.say/out, keyboard/navigation and the transactional Outbox.
Components: home, section header, provider/service/order/batch card, paginated list,
form step, preview, approval card, durable receipt, empty/error state and file export.
Presentation tokens and callback style rules belong in app/bot/keyboards.py.
Conversation owns screen contents; runtime owns Telegram transport and fallback.

## Accessibility

Plain Russian labels and visible text accompany icons and button styles. Monetary
statuses never depend on colors. Avoid dense multi-column rows; use at most two
long actions per row and place the main action alone where helpful. Native clients
provide keyboard navigation, screen readers and theme contrast; no custom motion
or flashing assets are introduced. All outputs remain usable without animations.

## Responsive behavior

Phone is the primary target; desktop and web retain the same functions. Telegram
decides widths. Long service titles belong in the message body, not unwieldy
buttons. Paginate large catalogs, selection sets and choice fields. All callback
data fits 64 UTF-8 bytes; keyboards respect Telegram limits.

## Interaction states

- Loading: acknowledge the callback immediately through the durable response path;
  do not imply a purchase has succeeded while queued.
- Empty: explain what is absent and offer a next step or Back.
- Error: explain how to recover and retain navigation; escape untrusted content.
- Success: distinguish a saved draft, queued intent, accepted provider ID, and
  completed external execution. Financial receipts are persistent messages.
- Disabled/stale: revalidate role, dialog version, snapshot and business state.
- Deleted screen: a definite Telegram edit rejection may create a fresh screen.
  A network timeout must retry the edit, not send a duplicate new message.
- Repeated click: an unchanged screen counts as delivered; no new purchases.

## Content voice

Direct and concise. Explain an action before its irreversible step. Show quantities,
currency totals, exclusions and pending evidence. Use the same Russian terms for
the same concepts throughout catalog, orders, batches, limits and reports.
Do not expose traceback, tokens, private panel balances to employees, or raw HTTP.

## Implementation constraints

Python/aiogram 3.34; PostgreSQL Inbox/Outbox; no new runtime dependencies required.
Native API behavior is verified against official Telegram docs and installed SDK.
Edits, fallbacks and callback acknowledgement are regression tested using actual
aiogram models and an isolated PostgreSQL database. All business regressions remain
mandatory after the redesign. Live Telegram acceptance and simulated provider
lifecycles are reported separately from unperformed paid provider operations.

## Open questions

The user approved the simplified artwork direction and authorized the complete
screen series and continued implementation. Technical design and native Telegram
polish remain delegated. No further visual approval blocks implementation.
