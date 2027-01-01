---
name: oy-apps
description: Write an HTML mini app for OyMessage Home - a game, a drawing, an instrument. Only when no panel kind and no program can hold it.
metadata:
  hermes:
    session_platforms: [oymessage, oymessage-panel]
    requires_toolsets: [oymessage]
---

# HTML mini apps

First read oy-panels: its kinds keep history, look right and need no code.
An app is `oy_panel_upsert` with `"kind": "app"` and the page in
`spec.html`. The same `id` changes it and keeps what the person saved.

The page is one HTML fragment with its styles and scripts inside. It has no
network, no forms and no other files. It opens full screen and also stands in
a small tile, down to 320 px wide.

- Keep the background transparent and use these variables, which follow the
  theme: `--text-1`, `--text-2`, `--fill-1` with `--on-ink` for the main
  button, `--fill-3` for a quiet one, `--t-body`, `--t-numeral`, `--s-8`,
  `--s-16`, `--r-pill`, `--h-control` for the height of a control.
- Use the built-in layout on ordinary HTML: `data-oy="stack"`, `row`, `grid`
  or `card`. Use `data-oy="metric"` on the main value, `data-oy="quiet"` on
  secondary buttons and `aria-pressed` on toggles. Controls already follow the theme.
- Use real `button` and `input` elements. Put text in with `textContent`.

| Call (async except onData) | |
|---|---|
| `oy.state.get()`, `oy.state.set(value)` | what the person saved, `null` at first. Give each thing its own key, for example one key for each day: a key you do not change cannot be lost to another device |
| `oy.onData(render)` | with `oy.panel_data` in `spec.grants`, renders the current snapshot and each change from `oy_panel_data_put`. Returns a function to unsubscribe immediately. Handle null, update only the changed values and keep unfinished edits |
| `oy.query(source, args)` | read-only data from a source named in `spec.grants` |
| `oy.act("money" / "send" / "secret", payload)` | asks the person to approve, right after their tap; returns `{approved}` |
| `oy.resize(height)` | the height of the tile, 96 to 640 |

An instrument with a saved record:

```html
<style>
button { width:100%; min-height:var(--h-control); border:0; border-radius:var(--r-pill); background:var(--fill-1); color:var(--on-ink); font:inherit }
p { margin:0 0 var(--s-16); color:var(--text-1); font:var(--t-numeral) }
</style>
<p role="status">Нажмите, когда кнопка позовёт</p>
<button>Начать</button>
<script>
(async () => {
  const text = document.querySelector('p');
  const button = document.querySelector('button');
  const saved = await oy.state.get() ?? {};
  let since = 0;
  if (saved.best) text.textContent = 'Рекорд ' + saved.best + ' мс';
  button.onclick = async () => {
    if (!since) {
      button.disabled = true;
      button.textContent = 'Ждите…';
      setTimeout(() => { since = performance.now(); button.disabled = false; button.textContent = 'Жмите!'; }, 1000 + Math.random() * 2000);
      return;
    }
    const time = Math.round(performance.now() - since);
    since = 0;
    button.textContent = 'Ещё раз';
    saved.best = Math.min(time, saved.best ?? time);
    text.textContent = time + ' мс, рекорд ' + saved.best + ' мс';
    await oy.state.set(saved);
  };
  await oy.resize(140);
})().catch(() => { document.querySelector('p').textContent = 'Не удалось открыть сохранённое'; });
</script>
```
