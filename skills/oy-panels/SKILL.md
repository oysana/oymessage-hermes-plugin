---
name: oy-panels
description: Make, change, fill or remove a panel on the person's OyMessage Home - habits, lists, plans, trackers, budgets, countdowns, weather, digests, project status.
metadata:
  hermes:
    session_platforms: [oymessage, oymessage-panel]
    requires_toolsets: [oymessage]
---

# Home panels

A panel stays on Home for months and keeps everything the person does in it.
You say what it is. OyMessage draws it, saves every tap and shows how fresh
the data are.

Only the agent with the Oy role makes, changes and deletes panels.
`oy_panel_list` says under `oy` who it is. If it is not you, ask that agent
once with `message_agent` and give the full definition: id, kind, title, spec,
source. If it is you, you manage every agent's panels, and a teammate may ask
you for one.

1. Call `oy_panel_list`. A panel about the same thing exists: change that one,
   with its `id`. Never delete a panel to make it again.
2. Take the first kind in the table that fits.
3. Call `oy_panel_upsert`. An error names the field to fix: fix it and call
   again. Say it is done only after `"ok": true`, and pass on a `warning`.

| The person wants | kind |
|---|---|
| to do something every day and count it: water, prayers, steps | `habit` |
| to tick things off: shopping, packing, documents | `checklist` |
| to follow steps on days: training, study, a trip | `plan` |
| to watch a number over months: weight, mileage, pages | `tracker` |
| to see how long is left | `countdown` |
| to keep spending under limits | `budget` |
| the weather in a place | `weather` |
| news or mail, gathered regularly | `brief` |
| the state of a project and its milestones | `project` |
| a few figures you work out | `facts` |
| something none of these can hold | `program`, then `app` |

## Kinds the person fills

They need no source. An item `id` is what its history hangs on: keep it when
you rename the item, and use a new one only for a new thing.

```json
{"id": "habits", "kind": "habit", "title": "Привычки", "icon": "mug", "spec": {"items": [{"id": "water", "title": "Вода", "goal": 8, "unit": "стаканов"}, {"id": "walk", "title": "Прогулка", "weekdays": [1, 3, 5]}]}}
```

```json
{"id": "trip-packing", "kind": "checklist", "title": "Собрать в поездку", "icon": "package", "spec": {"items": [{"id": "passport", "title": "Паспорт", "group": "Документы"}, {"id": "charger", "title": "Зарядка", "group": "Техника"}]}}
```

```json
{"id": "training", "kind": "plan", "title": "Тренировки", "icon": "spiral_calendar", "spec": {"items": [{"id": "legs", "title": "Ноги и спина", "day": "2026-12-28", "time": "19:00", "detail": "Приседания 3×12"}, {"id": "cardio", "title": "Быстрая ходьба", "day": "2026-12-30"}]}}
```

```json
{"id": "weight", "kind": "tracker", "title": "Вес", "icon": "chart_increasing", "spec": {"items": [{"id": "weight", "title": "Вес", "unit": "кг", "goal": 78, "better": "down"}]}}
```

```json
{"id": "nauryz", "kind": "countdown", "title": "До Наурыза", "icon": "spiral_calendar", "spec": {"date": "2027-03-21", "what": "Наурыз"}}
```

`budget` counts in the smallest unit: 120 000 ₸ is 12000000.

```json
{"id": "spending", "kind": "budget", "title": "Расходы", "icon": "money_bag", "spec": {"currency": "KZT", "period": "month", "items": [{"id": "food", "title": "Продукты", "limitMinor": 12000000}, {"id": "taxi", "title": "Такси", "limitMinor": 3000000}]}}
```

When the person tells you what they did, write it in the panel:

```json log
{"id": "habits", "ops": [{"op": "count", "item": "water", "by": 1}]}
```

```json log
{"id": "spending", "ops": [{"op": "entry", "entry": {"type": "spend", "item": "food", "amountMinor": 450000, "note": "Магнум"}}]}
```

## Kinds that need fresh data

OyMessage reads the weather itself.

```json
{"id": "weather-astana", "kind": "weather", "title": "Погода", "icon": "sun_behind_cloud", "spec": {"place": {"name": "Астана", "latitude": 51.17, "longitude": 71.45}}}
```

For `brief`, `project` and `facts` get the real data first and send them in
`data`. When it must stay fresh, add an `agent` source. OyMessage makes the
scheduled job, pauses it with the panel and removes it with the panel, so
never make a job for a panel yourself. In `prompt` say what to bring and
where from.

```json
{"id": "news-ai", "kind": "brief", "title": "Новости ИИ", "icon": "books", "spec": {"topics": ["ИИ"]}, "source": {"type": "agent", "cron": "0 8 * * *", "prompt": "Три главные новости об ИИ за сутки, со ссылками"}, "data": {"items": [{"title": "Вышла новая открытая модель", "detail": "Работает на ноутбуке", "url": "https://example.org/model", "from": "example.org"}]}}
```

```json
{"id": "launch", "kind": "project", "title": "Запуск сайта", "icon": "ledger", "spec": {"goal": "Открыть сайт к 1 февраля"}, "data": {"status": "on_track", "summary": "Дизайн готов, осталась оплата", "items": [{"id": "design", "title": "Дизайн", "state": "done"}, {"id": "payments", "title": "Оплата", "state": "doing", "due": "2027-01-20"}]}}
```

```json
{"id": "sales", "kind": "facts", "title": "Продажи", "icon": "chart_increasing", "spec": {}, "source": {"type": "agent", "cron": "0 20 * * 5", "prompt": "Сумма и число продаж за неделю из таблицы продаж"}, "data": {"view": {"sentence": {"lead": "4,8 млн ₸ за месяц", "tail": "на 12 % выше октября"}, "tiles": [{"label": "Сделок", "value": "37"}]}}}
```

Later runs bring new data with `oy_panel_data_put`. When the data cannot be
had, send the reason. The panel keeps the last good data and shows it:

```json data
{"id": "news-ai", "failed": "Источник новостей не отвечает"}
```

## Changing a panel

The same call with the same `id` replaces what you wrote and keeps what the
person did. A name, a goal, a size or a place the person set themselves wins
over yours. When you take away something they have history in, the call is
refused and says so. Keep it, or list it in `retire` if they asked for that.
A better kind for an old panel takes the count along with `carry`.

`oy_panel_read` shows what the person did. Do not copy it into `spec` or
`data`.

## program: only when no kind fits

One of the oy-genui cards over live data, or your own arithmetic. `$name = 0`
is a value the person changes and OyMessage keeps. Give each source of
`Query(source, args, first value, seconds)` in `grants`.

```json
{"id": "tips", "kind": "program", "title": "Чаевые", "icon": "money_bag", "spec": {"program": "root = Card([sums, bill, rate])\n$bill = 10000\n$rate = 10\nsums = Facts(\"Чаевые\", [{label: \"Счёт\", value: $bill + \" ₸\"}, {label: \"Чаевые\", value: @Round($bill * $rate / 100) + \" ₸\"}])\nbill = Buttons([Button(\"− 1 000\", @Set($bill, $bill > 1000 ? $bill - 1000 : 0)), Button(\"+ 1 000\", @Set($bill, $bill + 1000))])\nrate = Buttons([Button(\"10 %\", @Set($rate, 10)), Button(\"15 %\", @Set($rate, 15))])", "miniapp": true}}
```

```json
{"id": "agent-usage", "kind": "program", "title": "Расход агента", "icon": "key", "spec": {"program": "root = Facts(\"За всё время\", [{label: \"Токены\", value: used.tokens}, {label: \"Стоимость\", value: \"$\" + @Round(used.cost_usd)}])\nused = Query(\"oy.usage\", {}, {tokens: 0, cost_usd: 0}, 900)", "grants": ["oy.usage"]}}
```

A game or a drawing needs `app`: read oy-apps.
