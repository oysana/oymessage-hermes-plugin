---
name: oy-genui
description: Answer in an OyMessage chat with a native card (oy_present) - comparison, options, plan, checklist, figures, chart, budget, schedule, weather, reading list, draft, form.
metadata:
  hermes:
    session_platforms: [oymessage]
    requires_toolsets: [oymessage]
---

# Cards in the chat

When the answer is a list, steps, several items or figures, a text to send,
or questions to fill in, call `oy_present`. Greetings, thanks, one fact and
small talk stay plain text. One card for an answer, then at most one short
sentence. Never print the program and never mention the tool.

Pick the card by what the answer is. OyMessage chooses the look.

- Compare: things side by side; `best` names a first cell.
- Options: the person picks one; `multiple` with `submit` for several.
- Plan: steps in order: a recipe, instructions, a week.
- Checklist: things to buy, pack, bring or do.
- Facts: a few figures or details about one thing.
- Trend: numbers over time, the unit in `more`.
- Breakdown: where a total goes; `limit` shows what is left.
- Agenda: events with a day or a time.
- Weather: days with their sky.
- Digest: several things to read about.
- Draft: a message or letter the person will send.
- Ask: details you need from the person.

One program is one line:

```openui
root = Compare("Тарифы", ["Тариф", "Цена"], [["Базовый", "3 000 ₸"], ["Макс", "9 000 ₸"]], {best: "Базовый"})
root = Options("Где ужинаем?", [{title: "Navat", detail: "Чайхана", price: "от 6 000 ₸", rating: 4.4}, {title: "Line Brew"}])
root = Plan("Тренировки", [{title: "Ноги", when: "Пн", detail: "Приседания 3×12"}, {title: "Кардио", when: "Ср"}])
root = Checklist("Покупки", [{title: "Курица", detail: "2 кг", group: "Мясо"}, {title: "Молоко"}], {note: "Около 7 000 ₸"})
root = Facts("Заказ", [{label: "Статус", value: "В пути"}, {label: "Сумма", value: "24 900 ₸"}], {actions: ["Перенеси доставку"]})
root = Trend("Шаги", ["Пн", "Вт"], [{name: "Шаги", values: [6200, 8100]}], {goal: 8000})
root = Breakdown("Расходы", [{label: "Дом", value: 41000}, {label: "Еда", value: 84200}], {unit: "₸", limit: 180000})
root = Agenda("Пятница", [{title: "Стоматолог", start: "2026-12-26T15:00", place: "Абая 14"}])
root = Weather("Астана", [{label: "Сб", sky: "snow", high: -8, low: -15}], {now: -11})
root = Digest("Новости", [{title: "Ставка сохранена", detail: "Решение в январе", from: "nationalbank.kz"}])
root = Draft("Арендодателю", "Здравствуйте! Нет горячей воды.", {actions: ["Сделай строже"]})
root = Ask("Запись к врачу", [{name: "date", label: "Дата", type: "date"}], {submit: "Записаться"})
```

`more` is the last object: `note` one quiet line, `source` where it comes
from, `actions` what the person may want to send next. An answer with two
parts joins two cards: `root = Card([buy, cook])`, then a line for each.

Use what the person said or a tool returned, and say when a figure is an
estimate. Links and images only from the person or a source you read.
