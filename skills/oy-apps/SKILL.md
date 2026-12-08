---
name: oy-apps
description: Build, update, or remove interactive HTML mini apps on OyMessage Home.
---

# Mini apps on Home

Prefer an OpenUI mini app (`oy_miniapp_upsert`, read oy-panels): it is drawn
by OyMessage and keeps its `$state` without code. Use the HTML app below only
when OpenUI cannot express the app. Either kind is pinned to Home when created
and stays until the person unpins it; a small tile opens the app full screen,
so design for a full-height column as well as a card.

Use `oy_app_upsert` with `title`, an icons3d name in `icon`, self-contained `html`, the smallest useful list of `grants`, and `size` (`S`, `M`, or `L`). Use the supplied `id` when the request includes one; otherwise choose a short `id` that names the app (`water-tracker`). Keep that ID when you update or retry: a call without an `id` always adds a new app, and the same ID keeps its state and the previous version. Report success after the tool returns a saved record. Use `oy_app_delete` by ID when the user asks to remove an app and its data.

When the user asks you to change what an existing app holds (add a habit, tick a task, fill it with their real items), use `oy_app_state_get` by ID, keep the shape the app already reads, and save with `oy_app_state_put` and the returned `rev`. Do not rebuild the app for a data change, and do not edit store files on disk.

Write a fragment with inline styles and scripts. Keep it under 512 KiB of UTF-8. Use inline SVG or data images, system fonts, and fragments for local anchors. The iframe starts with an opaque origin and blocks external scripts, requests, forms, nested frames, and popups. Use the bridge for data and persistence.

## Match OyMessage Home

The Home card supplies the title, icon, and glass over the live sky. Keep the app background transparent and give the content one clear job. Use a single column on narrow phones and verify at 320 px. Use native semantic buttons and inputs with custom styling, keyboard focus, and touch targets of at least `--h-control`. Render asynchronous status and empty states in place. Use `textContent` for source data and escape any text embedded in the bundle.

CSS variables follow both themes and update with the sky:

- `--text-1`, `--text-2`, `--text-3` provide text hierarchy. `--fill-1` and `--on-ink` are the primary action pair. `--fill-3`, `--stroke-1`, and `--focus` style secondary controls.
- `--t-body`, `--t-caption`, and `--t-numeral` set type. Use tabular numbers for values. Space content with `--s-8`, `--s-12`, and `--s-16`. Use `--r-pill` for actions and `--r-field` for inputs.
- `--sky-1` through `--sky-4` expose live stops for small data accents. Keep status colors to `--success`, `--attention`, and `--danger-text`.

## Bridge

Every call returns a promise. Handle rejections. Load once on open or after a deliberate user action.

| Call | Result |
|---|---|
| `oy.query(source, args)` | Read-only JSON from a source explicitly listed in your app grants. `oy.tasks` takes optional `limit` (1–50) and returns Hermes session and cron summaries. `oy.weather` takes `latitude` and `longitude` and returns current Open-Meteo readings. `oy.usage`, `oy.panel_data`, and configured `oy.http_json` are also available. `oy.calendar` and `oy.mail` depend on server support. |
| `oy.state.get()`, `oy.state.set(value)` | Read or replace one persistent JSON value for the app, up to 64 KiB. A new app starts with `null`. Store only the user data the app needs. |
| `oy.act(kind, payload)` | Request host approval for `money`, `send`, or `secret` after a user gesture. The host displays the JSON intent and returns `{ approved: boolean }`. Actual payments, sends, and secret entry belong in a separate Hermes flow. Keep sensitive values out of the payload. |
| `oy.resize(height)` | Request a height in CSS pixels. The host applies 96–640 px and returns the applied height. |

### Habits

Grant nothing. Persist the day and its selection independently of the bundle version.

```html
<style>
button { min-height:var(--h-control); border:0; border-radius:var(--r-pill); padding:0 var(--s-16); background:var(--fill-1); color:var(--on-ink); font:inherit }
</style>
<button aria-pressed="false">Прогулка</button>
<script>
(async () => {
  const button = document.querySelector('button');
  const day = new Date().toLocaleDateString('sv-SE');
  const saved = await oy.state.get();
  button.setAttribute('aria-pressed', String(saved?.day === day && saved.done));
  button.onclick = async () => {
    const done = button.getAttribute('aria-pressed') !== 'true';
    await oy.state.set({ day, done });
    button.setAttribute('aria-pressed', String(done));
  };
  await oy.resize(96);
})().catch(() => {});
</script>
```

### Expense calculator

Grant `oy.tasks` for related task context. Amounts come from the person, since Hermes task summaries contain no financial amounts.

```html
<style>
input { max-width:100%; box-sizing:border-box; min-height:var(--h-control); border:0; border-radius:var(--r-field); background:var(--fill-3); color:var(--text-1); padding:0 var(--s-12); font:inherit }
output { display:block; font:var(--t-numeral); font-variant-numeric:tabular-nums }
</style>
<label>Суммы через пробел <input inputmode="decimal"></label>
<output>0 ₸</output><p role="status"></p>
<script>
const input = document.querySelector('input');
const output = document.querySelector('output');
input.oninput = () => {
  const amounts = input.value.trim().split(/\s+/).map(value => Number(value.replace(',', '.')));
  const sum = amounts.reduce((total, amount) => total + amount, 0);
  output.textContent = Number.isFinite(sum) ? sum.toLocaleString('ru-RU') + ' ₸' : 'Проверьте суммы';
};
oy.query('oy.tasks', { limit: 5 }).then(({ sessionCount }) => {
  document.querySelector('p').textContent = 'Сессии Hermes: ' + sessionCount;
}).catch(() => { document.querySelector('p').textContent = 'Задачи временно недоступны'; });
oy.resize(164);
</script>
```

### Weather chart

Grant `oy.weather`. Compare current and apparent temperature with two labeled bars.

```html
<style>
.bar { height:8px; border-radius:var(--r-pill); background:var(--fill-1) }
p { margin:0 0 var(--s-8) }
</style>
<div id="chart" role="status">Получаем погоду в Астане…</div>
<script>
const chart = document.querySelector('#chart');
oy.query('oy.weather', { latitude: 51.1694, longitude: 71.4491 }).then(({ current }) => {
  chart.textContent = '';
  for (const [name, value] of [['Сейчас', current.temperature_2m], ['Ощущается', current.apparent_temperature]]) {
    const row = document.createElement('p');
    row.textContent = name + ': ' + Math.round(value) + ' °C';
    const bar = document.createElement('div');
    bar.className = 'bar';
    bar.style.width = Math.max(4, Math.min(100, (value + 45) / 0.9)) + '%';
    row.append(bar);
    chart.append(row);
  }
}).catch(() => { chart.textContent = 'Прогноз временно недоступен'; });
oy.resize(132);
</script>
```
