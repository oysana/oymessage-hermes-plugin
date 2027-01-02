var e=`<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="frame-src 'none'; base-uri 'none'"><style>html,body,iframe{margin:0;width:100%;height:100%;border:0;display:block}</style><body></body>`,t=`ink.on-ink.text-1.text-2.text-3.fill-1.fill-1-hover.fill-3.fill-3-active.stroke-1.stroke-2.glass.surface-solid.paper-raised.focus.danger.danger-text.success.attention.info.font-ui.font-display.font-mono.t-title.t-heading.t-body.t-body-strong.t-small.t-small-strong.t-caption.t-numeral.t-display.s-2.s-4.s-8.s-12.s-16.s-20.s-24.s-32.s-40.r-field.r-tile.r-card.r-pill.h-control.h-control-lg.stroke-control.fill-3-hover.tile.dur-press.ease-out.sky-1.sky-2.sky-3.sky-4`.split(`.`);function n(){let e=document.documentElement,n=getComputedStyle(e);return{lang:e.lang===`en`?`en`:`ru`,mode:e.dataset.theme===`dark`?`dark`:`light`,tokens:Object.fromEntries(t.map(e=>[`--${e}`,n.getPropertyValue(`--${e}`).trim()]))}}function r(e){return JSON.stringify(e).replaceAll(`<`,`\\u003c`)}function i(e,t){let{lang:i,mode:a,tokens:o}=n();return`<!doctype html><html lang="${i}" data-theme="${a}"><head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'; frame-src 'none'">
<meta name="referrer" content="no-referrer">
<style>
:root { color-scheme:${a}; ${Object.entries(o).map(([e,t])=>`${e}:${t};`).join(``)} }
html { scrollbar-width:none; overscroll-behavior:contain; }
/* App styles, even a single element selector, take precedence over every default state. */
@layer oy {
  :where(body, main, section, article, [data-oy="stack"], [data-oy="card"], [data-oy="grid"]):not([hidden]) {
    display:grid; grid-template-columns:minmax(0, 1fr); align-content:start; gap:var(--s-12);
  }
  body { margin:0; padding:var(--s-4); color:var(--text-1); font:var(--t-body); overflow-wrap:anywhere; accent-color:var(--fill-1); }
  *, *::before, *::after { box-sizing:border-box; }
  h1, h2, h3, h4, h5, h6, p, ul, ol, dl, dd, figure, pre { margin:0; }
  h1, h2 { font:var(--t-heading); letter-spacing:-0.01em; text-wrap:balance; }
  h3, h4, h5, h6, th { font:var(--t-body-strong); }
  small, figcaption, dt { font:var(--t-small); color:var(--text-2); }
  [data-oy="metric"] { font:var(--t-numeral); font-variant-numeric:tabular-nums; }
  [data-oy="card"] { padding:var(--s-16); border-radius:var(--r-tile); background:var(--tile); }
  [data-oy="grid"]:not([hidden]) { grid-template-columns:repeat(auto-fit,minmax(min(100%, 16rem),1fr)); }
  [data-oy="row"]:not([hidden]) { display:flex; flex-wrap:wrap; align-items:center; gap:var(--s-8); }
  [data-oy="row"] > * { min-width:0; max-width:100%; }
  img, canvas, video, svg, progress, meter { max-width:100%; }
  img, video, canvas { height:auto; }
  pre { overflow:auto; }
  pre, code { font-family:var(--font-mono); }
  table { width:100%; border-collapse:collapse; font-variant-numeric:tabular-nums; }
  th, td { padding:var(--s-8); text-align:start; border-bottom:1px solid var(--stroke-2); }
  button, input, select, textarea { min-width:0; max-width:100%; font:inherit; color:inherit; }
  button, select, textarea, input:where(:not([type=checkbox],[type=radio],[type=range],[type=color],[type=file])) {
    min-height:var(--h-control-lg); border:1px solid var(--stroke-control); border-radius:var(--r-field);
    padding:var(--s-8) var(--s-12); font-size:16px; background:var(--fill-3);
  }
  input:is([type=checkbox],[type=radio]) { justify-self:start; }
  label:has(input:is([type=checkbox],[type=radio])):not([hidden]) {
    display:flex; align-items:center; gap:var(--s-8); min-height:var(--h-control-lg);
  }
  textarea { resize:vertical; }
  input::placeholder, textarea::placeholder { color:var(--text-3); opacity:1; }
  :is(input, textarea, select)[aria-invalid=true] { border-color:var(--danger-text); }
  button, input:is([type=button],[type=submit],[type=reset]) {
    border:0; border-radius:var(--r-pill); padding:var(--s-8) var(--s-16);
    font:var(--t-body-strong); color:var(--on-ink); background:var(--fill-1); cursor:pointer;
  }
  button:is([aria-pressed=false],[data-oy="quiet"]) { color:var(--text-1); background:var(--fill-3); }
  :focus-visible { outline:2px solid var(--focus); outline-offset:2px; }
  :disabled { opacity:.5; cursor:default; }
  @media (hover:hover) and (pointer:fine) {
    button:enabled:hover { background:var(--fill-1-hover); }
    button:enabled:is([aria-pressed=false],[data-oy="quiet"]):hover { background:var(--fill-3-hover); }
  }
  button:enabled:active { background:var(--fill-1-hover); }
  button:enabled:is([aria-pressed=false],[data-oy="quiet"]):active { background:var(--fill-3-active); }
  @media (prefers-reduced-motion:no-preference) {
    button { transition:background-color var(--dur-press) var(--ease-out), scale var(--dur-press) var(--ease-out); }
    button:enabled:active { scale:.98; }
  }
}
</style>
<script>
(() => {
  const channel = new MessageChannel();
  const port = channel.port1;
  const pending = new Map();
  const readers = new Set();
  let snapshot;
  let sequence = 0;
  let writes = Promise.resolve();
  port.onmessage = ({ data }) => {
    if (data?.theme) {
      const root = document.documentElement;
      root.lang = data.theme.lang;
      root.dataset.theme = data.theme.mode;
      root.style.colorScheme = data.theme.mode;
      for (const [key, value] of Object.entries(data.theme.tokens)) root.style.setProperty(key, value);
      return;
    }
    if (typeof data?.panelData === 'string') {
      snapshot = data.panelData;
      for (const read of readers) deliver(read);
      return;
    }
    const task = pending.get(data?.id);
    if (!task) return;
    pending.delete(data.id);
    if (data.error) task.reject(new Error(data.error));
    else task.resolve(data.result);
  };
  function call(op, values = {}) {
    return new Promise((resolve, reject) => {
      if (pending.size >= 16) return reject(new Error(document.documentElement.lang === 'en' ? 'Too many requests' : 'Слишком много запросов'));
      const id = ++sequence;
      const json = JSON.stringify({ id, op, ...values });
      if (new TextEncoder().encode(json).length > 66 * 1024) return reject(new Error(document.documentElement.lang === 'en' ? 'Request too large' : 'Запрос слишком большой'));
      pending.set(id, { resolve, reject });
      port.postMessage(json);
    });
  }
  function deliver(read) {
    const value = snapshot;
    queueMicrotask(() => { if (readers.has(read)) read(JSON.parse(value)); });
  }
  Object.defineProperty(window, 'oy', { value: Object.freeze({
    query: (source, args = {}) => call('query', { source, args }),
    onData(read) {
      if (typeof read !== 'function') throw new TypeError('oy.onData(callback)');
      readers.add(read);
      if (snapshot !== undefined) deliver(read);
      return () => readers.delete(read);
    },
    state: Object.freeze({
      get: () => writes.then(() => call('get')),
      set: (state) => {
        const next = writes.then(() => call('set', { state }));
        writes = next.catch(() => {});
        return next;
      }
    }),
    act: (kind, payload) => call('act', { kind, payload }),
    resize: (height) => call('resize', { height }),
  }) });
  const reportBlocked = () => { call('blocked').catch(() => {}); };
  addEventListener('securitypolicyviolation', reportBlocked);
  addEventListener('error', (event) => {
    if (event.error?.name === 'SecurityError') reportBlocked();
  });
  addEventListener('unhandledrejection', (event) => {
    if (event.reason?.name === 'SecurityError') reportBlocked();
  });
  parent.parent.postMessage({ type: 'oy-mini-app', nonce: ${r(t)} }, ${r(location.origin)}, [channel.port2]);
})();
<\/script>
</head><body>${e}`}export{i as n,n as r,e as t};