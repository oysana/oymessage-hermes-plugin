---
name: oy-panels
description: Create, refresh, or remove a durable Home panel in OyMessage.
---

# Home panels and mini apps

OyMessage Home is a pinned surface: what you put there stays, across reloads,
devices and restarts, until the person unpins or deletes it. A chat ending
never removes an item, and you never remove one unless the person asks.
A fenced OpenUI block in chat makes a chat card, not a Home item.

Home items are OpenUI programs drawn by OyMessage's OpenUI library. Read
[reference.md](reference.md) for the syntax. Two kinds:

- a **panel** shows data at a glance: `oy_panel_upsert` with `kind: "genui"`;
- a **mini app** is a small tool with its own state (a tip calculator, a habit
  tracker): `oy_miniapp_upsert`. Its tile opens it full screen.

## Common fields

- `id`: a short id that names the item (`weather-astana`, `tip-calc`). Keep it.
  Calling again with the same `id` replaces the item, so a retry never leaves
  a second one. A call without an `id` always adds a new item.
- `title`, and an icons3d `icon` (`sun_behind_cloud`, `money_bag`, `ledger`).
- `pin`: leave it out. A new item is pinned to Home. Send `false` only when
  the person asked to save it without pinning; send `true` to put an item the
  person unpinned back on Home when they ask.
- `tile`: leave it out to let Home choose, or `small` (one cell), `wide` (two
  cells across, charts and tables), `tall` (two cells down, long lists). The
  person may resize it later; your next update keeps their choice.

Report success only after the tool returns a saved record. An invalid program
returns an error naming the line: fix it and call again.

## Panels

Pass `title`, `icon`, `kind: "genui"`, the raw OpenUI `program`, `grants`,
`size` (`S`, `M` or `L`, a hint) and `refresh`. Use a `Card` root and a
`Query` statement for each live source, and include that source in `grants`.
Use defaults that read clearly before the first result arrives. Set
`refresh.onOpen` and use `refresh.everySec` or Query's fourth argument for
the polling interval in seconds. Home shows when the panel last updated
(«Обновлено 5 минут назад») and offers a refresh, so choose an interval that
fits the data. Source queries do not start agent turns. Hermes panels support
read-only queries. Use `@ToAssistant` for a write request. Keep the panel's
ID for any scheduled refresh. To remove a panel that you scheduled, remove its
cron job before calling `oy_panel_delete`.

- `oy.weather` takes `latitude` and `longitude`. It returns the Open-Meteo payload with `current` and `current_units`.
- `oy.tasks` takes an optional `limit`. It returns `sessions`, `cron`, `sessionCount`, and `cronCount` for the profile.
- `oy.usage` takes `{}`. It returns historical `tokens` and `cost_usd` recorded by Hermes.
- `oy.http_json` takes `url`. Use only a public HTTPS URL already approved by the person in the profile config.
- `oy.panel_data` takes `{}` and reads that panel's latest snapshot. Write a JSON object with `oy_panel_data_put({id, data})`. The next poll reads the new snapshot.

A whole call, a weather panel for Astana (the program is one JSON string with
real line breaks written as `\n`):

```json
{"id": "weather-astana", "title": "Погода", "icon": "sun_behind_cloud", "kind": "genui", "program": "root = Card([CardHeader(\"Астана\"), TextContent(weather.current.temperature_2m + \" °C\")])\nweather = Query(\"oy.weather\", {latitude: 51.1694, longitude: 71.4491}, {current: {temperature_2m: \"—\"}}, 900)", "grants": ["oy.weather"], "size": "S", "refresh": {"onOpen": true, "everySec": 900}}
```

Keep the program free of passwords, payment prompts, sign-in forms and
approval imitations. A button may send a normal user turn with `@ToAssistant`.
Use a visible request for changes that require the person's approval.

## Mini apps

Call `oy_miniapp_upsert` with `id`, `title`, `icon` and an OpenUI `program`.
Its `$variables` are the app's state: declare each with a default
(`$bill = 10000`) and change it with buttons, `@Set($bill, $bill + 1000)`,
or `@Reset($bill, $rate)`. OyMessage saves the state in the profile after
every change, so the app reopens exactly as it was left, on any device. Show
values with `+`, arithmetic and `? :` (`$rate == 15 ? "primary" : "secondary"`
marks the chosen button). Add `grants` only for sources the app queries.
To change what an existing app holds, use `oy_app_state_get` and
`oy_app_state_put` by its id instead of rebuilding it.

Tip calculator (`money_bag`):

```openui
root = Card([CardHeader("Калькулятор чаевых", "Счёт " + $bill + " ₸ · " + $rate + " %"), bills, rates, result, reset])
$bill = 10000
$rate = 10
bills = Buttons([Button("− 1000", @Set($bill, $bill > 1000 ? $bill - 1000 : 0), "secondary"), Button("+ 1000", @Set($bill, $bill + 1000), "secondary"), Button("+ 10000", @Set($bill, $bill + 10000), "secondary")])
rates = Buttons([Button("10 %", @Set($rate, 10), $rate == 10 ? "primary" : "secondary"), Button("15 %", @Set($rate, 15), $rate == 15 ? "primary" : "secondary"), Button("20 %", @Set($rate, 20), $rate == 20 ? "primary" : "secondary")])
result = EntityList([{left: "Чаевые", right: @Round($bill * $rate / 100) + " ₸", rightVariant: "number"}, {left: "Итого", right: @Round($bill * (100 + $rate) / 100) + " ₸", rightVariant: "number"}])
reset = Buttons([Button("Сбросить", @Reset($bill, $rate), "tertiary")])
```

Habit tracker (`check_mark_button`):

```openui
root = Card([CardHeader("Привычки", "Отмечено " + (($water ? 1 : 0) + ($walk ? 1 : 0) + ($read ? 1 : 0)) + " из 3"), habits, Buttons([Button("Новый день", @Reset($water, $walk, $read), "tertiary")])])
$water = false
$walk = false
$read = false
habits = Buttons([Button(($water ? "✓ " : "") + "Вода", @Set($water, !$water), $water ? "primary" : "secondary"), Button(($walk ? "✓ " : "") + "Прогулка", @Set($walk, !$walk), $walk ? "primary" : "secondary"), Button(($read ? "✓ " : "") + "Чтение", @Set($read, !$read), $read ? "primary" : "secondary")], "column")
```

Use an HTML mini app (`oy_app_upsert`, read oy-apps) only when OpenUI cannot
express the app, for example a canvas game.

## Data panels (older typed format)

Earlier panels used `kind: "data"` with a `view` (`sentence`, `tiles`,
`chart`, `rows`, `note`, `actions`) that OyMessage drew itself. They still
show and you may update one in place with `oy_panel_data_put`; make new
panels as OpenUI programs.

## Gallery examples

**Weather** (`sun_behind_cloud`, `S`). Astana example, grant `oy.weather`,
poll every 900 seconds.

```openui
root = Card([CardHeader("Астана"), TextContent(weather.current.temperature_2m + " °C")])
weather = Query("oy.weather", {latitude: 51.1694, longitude: 71.4491}, {current: {temperature_2m: "—"}}, 900)
```

**Usage** (`key`, `M`). Grant `oy.usage`, poll every 300 seconds. Label the
numbers as recorded usage. A quota remaining requires its own source.

```openui
root = Card([CardHeader("Использование Hermes"), TextContent(totals.tokens + " токенов"), TextContent("$" + (@Round(totals.cost_usd * 100) / 100))])
totals = Query("oy.usage", {}, {tokens: 0, cost_usd: 0}, 300)
```

**Calendar** (`spiral_calendar`, `M`). Use the profile's calendar connector in
an agent turn and write a summary such as “Ср 14:00 · Встреча команды”.
Grant `oy.panel_data`.

```openui
root = Card([CardHeader("Календарь"), TextContent(snapshot.summary)])
snapshot = Query("oy.panel_data", {}, {summary: "Ожидаю события"}, 120)
```

**Inbox** (`incoming_envelope`, `M`). Read unread mail through the authorized
connector. Save counts or short summaries. Grant `oy.panel_data`.

```openui
root = Card([CardHeader("Входящие"), TextContent(snapshot.summary)])
snapshot = Query("oy.panel_data", {}, {summary: "Ожидаю сводку"}, 300)
```

**Expenses** (`ledger`, `M`). Read the person's expense source and store the
weekly total with its currency. Grant `oy.panel_data`.

```openui
root = Card([CardHeader("Расходы за неделю"), TextContent(snapshot.total)])
snapshot = Query("oy.panel_data", {}, {total: "Ожидаю данные"}, 900)
```

**Parcels** (`package`, `M`). Use the read-only carrier connector in an
agent turn and store the delivery status. Grant `oy.panel_data`.

```openui
root = Card([CardHeader("Посылки"), TextContent(snapshot.status)])
snapshot = Query("oy.panel_data", {}, {status: "Ожидаю статус"}, 900)
```

For scheduled digests use Hermes `cronjob_manage` (the agent tool for the
same scheduler as gateway `cron.manage`). Set
`continuity: true` and `deliver: "local"`. Ask the job to read the authorized
source and call `oy_panel_data_put` with the exact panel ID. Put the same
schedule in `refresh.cron` for display. Schedule the job once and retain
its job ID. If the connector is unavailable, tell the person what
connection is needed and keep the waiting state.

**Water** (`mug`, `S`). Grant `oy.panel_data`. Seed today's count using
`oy_panel_data_put`. Use a user turn to log each glass and update the
snapshot. Store a local date with the count so the next turn can roll over.

```openui
root = Card([CardHeader("Вода"), TextContent(snapshot.glasses + " из 8"), Buttons([Button("+ стакан", @ToAssistant("Запиши стакан воды в панель Вода"))])])
snapshot = Query("oy.panel_data", {}, {glasses: 0}, 60)
```
