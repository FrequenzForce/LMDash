'use strict';
// ---------- helpers ----------
const $ = id => document.getElementById(id);
const el = (tag, props = {}, ...kids) => {
  const n = Object.assign(document.createElement(tag), props);
  n.append(...kids.filter(k => k != null));
  return n;
};
const svg = (tag, attrs = {}, text) => {
  const n = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const k in attrs) n.setAttribute(k, attrs[k]);
  if (text != null) n.textContent = text;
  return n;
};
const compact = new Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 1 });
const num = v => v == null ? '–' : Math.abs(v) >= 10000 ? compact.format(v) : Math.round(v).toLocaleString('en');
const full = v => v == null ? '–' : Math.round(v).toLocaleString('en');
const tps = v => v == null ? '–' : v.toFixed(v < 100 ? 1 : 0) + ' tok/s';
const pct = (a, b) => b ? (100 * a / b).toFixed(1) + '%' : '–';
const gb = b => (b / 1e9).toFixed(1) + ' GB';
const dur = s => {
  if (s == null) return '–';
  if (s < 60) return s.toFixed(1) + 's';
  if (s < 3600) return Math.floor(s / 60) + 'm ' + Math.floor(s % 60) + 's';
  return Math.floor(s / 3600) + 'h ' + Math.floor(s % 3600 / 60) + 'm';
};
const fmt = (t, o) => new Date(t * 1000).toLocaleString([], o);
const HM = { hour: 'numeric', minute: '2-digit' }, MD = { month: 'short', day: 'numeric' };
const when = t => t == null ? '–' : fmt(t, { ...MD, ...HM });
const get = async (path, params = {}) => {
  const q = new URLSearchParams(Object.entries(params).filter(([, v]) => v !== '' && v != null));
  const r = await fetch(path + '?' + q);
  const body = await r.json();
  if (!r.ok) throw new Error(body.error || r.statusText);
  return body;
};

// ---------- state ----------
const RANGES = [['1h', 3600], ['6h', 21600], ['24h', 86400], ['7d', 604800], ['30d', 2592000], ['All', 0]];
const saved = new URLSearchParams(location.hash.slice(1));
const state = {
  range: RANGES.some(r => r[0] === saved.get('range')) ? saved.get('range') : '24h',
  model: saved.get('model') || '', status: '', sort: 'ended', dir: 'desc', offset: 0, open: new Set(),
};
const PAGE = 50;
const asTable = new Set();
let live = null, data = null, seq = 0, reqSeq = 0;

// Token kinds use slots 1-2; models take 3-8 in first-seen order, then grey.
const modelColor = m => {
  const i = data ? data.known_models.indexOf(m) : -1;
  return i >= 0 && i < 6 ? `var(--s${i + 3})` : 'var(--other)';
};
const names = () => Object.fromEntries((live?.api.models || []).map(m => [m.key, m.display_name]));
const label = m => names()[m] || m;
const ENGINES = { 'mlx-llm': 'MLX', mlx: 'MLX', splash: 'Splash' };
const engine = e => ENGINES[e] || e;
const engines = m => [...new Set((m?.loaded_instances || []).map(i => engine(i.engine)).filter(Boolean))].join(', ');
const uncounted = n => `${full(n)} request${n === 1 ? '' : 's'} not counted`;

// ---------- tooltip ----------
const tip = $('tip');
function showTip(title, rows, x, y) {
  tip.replaceChildren(el('p', { textContent: title }), ...rows.map(([name, value, color]) => {
    const key = el('i');
    if (color) key.style.background = color; else key.hidden = true;
    return el('div', {}, key, el('b', { textContent: value }), el('span', { textContent: name }));
  }));
  tip.hidden = false;
  const r = tip.getBoundingClientRect();
  tip.style.left = Math.max(8, x + 14 + r.width > innerWidth ? x - r.width - 14 : x + 14) + 'px';
  tip.style.top = Math.max(8, Math.min(y + 14, innerHeight - r.height - 8)) + 'px';
}
const hideTip = () => { tip.hidden = true; };
function hover(node, title, rows) {
  node.setAttribute('tabindex', 0);
  node.setAttribute('role', 'img');
  node.setAttribute('aria-label', title + ': ' + rows.map(r => r[0] + ' ' + r[1]).join(', '));
  node.addEventListener('pointermove', e => showTip(title, rows, e.clientX, e.clientY));
  node.addEventListener('pointerleave', hideTip);
  node.addEventListener('focus', () => { const b = node.getBoundingClientRect(); showTip(title, rows, b.right, b.top); });
  node.addEventListener('blur', hideTip);
}

// ---------- charts ----------
function buckets() {
  const { from, to, bucket: b, offset: o } = data, out = [];
  for (let t = Math.floor((from + o) / b) * b - o; t < to; t += b) out.push(t);
  return out;
}
const bucketName = t => data.bucket >= 86400 ? fmt(t, { weekday: 'short', ...MD })
  : fmt(t, { ...MD, ...HM }) + ' – ' + fmt(t + data.bucket, HM);
const bucketSize = () => {
  const b = data.bucket;
  return b < 3600 ? b / 60 + ' min' : b < 86400 ? b / 3600 + ' h' : b / 86400 + ' d';
};
function niceMax(v) {
  if (!(v > 0)) return 4;
  const step = v / 4, p = 10 ** Math.floor(Math.log10(step));
  return Math.max(4, 4 * p * [1, 2, 2.5, 5, 10].find(m => m * p >= step));
}
function timeTicks(from, to, width) {
  const steps = [300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800, 1209600, 2592000, 7776000];
  const max = Math.max(2, Math.floor(width / 84));
  const s = steps.find(x => (to - from) / x <= max) || 31536000, o = data.offset, out = [];
  for (let t = Math.ceil((from + o) / s) * s - o; t <= to; t += s) {
    out.push([t, (t + o) % 86400 === 0 || s >= 86400 ? fmt(t, MD) : fmt(t, HM)]);
  }
  return out;
}

function card(id, title, sub, legend, table, draw) {
  const fig = $(id), plot = el('div', { className: 'plot' });
  const btn = el('button', { textContent: asTable.has(id) ? 'Chart' : 'Table' });
  btn.setAttribute('aria-label', `Show ${title.toLowerCase()} as ${btn.textContent.toLowerCase()}`);
  btn.onclick = () => { asTable.has(id) ? asTable.delete(id) : asTable.add(id); renderCharts(); $(id).querySelector('button').focus(); };
  const key = el('div', { className: 'legend' }, ...legend.map(([name, color]) => {
    const i = el('i'); i.style.background = color;
    return el('span', {}, i, name);
  }));
  fig.replaceChildren(el('div', { className: 'head' },
    el('div', {}, el('h3', { textContent: title }), el('p', { textContent: sub })), btn), key, plot);
  if (!table.rows.length) { plot.append(el('p', { className: 'empty', textContent: 'No activity in this range' })); return; }
  if (asTable.has(id)) {
    plot.classList.add('table');
    plot.append(el('table', {}, el('thead', {}, el('tr', {}, ...table.cols.map((c, i) => el('th', { textContent: c, className: i ? 'num' : '' })))),
      el('tbody', {}, ...table.rows.map(r => el('tr', {}, ...r.map((c, i) => el('td', { textContent: c, className: i ? 'num' : '' })))))));
  } else draw(plot);
}

// Stacked columns, or a line when `line` is set. series: [{name, color, at: t => value|null}]
function timeChart(id, title, sub, series, { format = full, line = false } = {}) {
  const ts = buckets();
  const values = ts.map(t => series.map(s => s.at(t)));
  const rows = ts.map((t, i) => [bucketName(t), ...values[i].map(v => v == null ? '–' : format(v))])
    .filter((_, i) => values[i].some(v => v)).reverse();
  card(id, title, sub, series.length > 1 ? series.map(s => [s.name, s.color]) : [], { cols: ['Time', ...series.map(s => s.name)], rows }, plot => {
    const W = Math.max(280, plot.clientWidth), H = 210, L = 48, B = 24, T = 8, w = W - L - 4, h = H - B - T;
    const top = niceMax(Math.max(...values.map(v => line ? Math.max(...v.map(x => x || 0)) : v.reduce((a, b) => a + (b || 0), 0))));
    const y = v => T + h - h * v / top, band = w / ts.length;
    const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H });
    for (let i = 0; i <= 4; i++) {
      const v = top * i / 4;
      root.append(svg('line', { x1: L, x2: W - 4, y1: y(v), y2: y(v), class: i ? 'grid' : 'axis' }),
        svg('text', { x: L - 8, y: y(v) + 4, 'text-anchor': 'end' }, top >= 10000 ? compact.format(v) : v.toLocaleString('en')));
    }
    const span = ts.length * data.bucket;
    for (const [t, text] of timeTicks(ts[0], ts[0] + span, w)) {
      const x = L + w * (t - ts[0]) / span;
      if (x < L + 16 || x > W - 20) continue;
      root.append(svg('text', { x, y: H - 6, 'text-anchor': 'middle' }, text));
    }
    const bw = Math.max(1, Math.min(24, band - 2));
    if (line) {
      series.forEach((s, k) => {
        let d = '', pen = false;
        ts.forEach((t, i) => {
          const v = values[i][k];
          if (v == null) { pen = false; return; }
          const x = L + band * (i + .5), alone = !pen && values[i + 1]?.[k] == null;
          d += (pen ? 'L' : 'M') + x + ' ' + y(v);
          pen = true;
          if (alone) root.append(svg('circle', { cx: x, cy: y(v), r: 4, fill: s.color }));
        });
        root.append(svg('path', { d, fill: 'none', stroke: s.color, 'stroke-width': 2, 'stroke-linejoin': 'round', 'stroke-linecap': 'round' }));
      });
    } else ts.forEach((t, i) => {
      let base = T + h;
      const x = L + band * i + (band - bw) / 2;
      const last = values[i].reduce((a, v, k) => v ? k : a, -1);
      series.forEach((s, k) => {
        const v = values[i][k];
        if (!v) return;
        const size = h * v / top, gap = k !== last && size > 3 ? 2 : 0, y0 = base - size + gap, hh = Math.max(.75, size - gap);
        const r = k === last ? Math.min(4, bw / 2, hh) : 0;
        root.append(svg('path', { fill: s.color, d: `M${x} ${y0 + hh}V${y0 + r}Q${x} ${y0} ${x + r} ${y0}H${x + bw - r}Q${x + bw} ${y0} ${x + bw} ${y0 + r}V${y0 + hh}Z` }));
        base -= size;
      });
    });
    ts.forEach((t, i) => {
      if (!values[i].some(v => v)) return;
      const hit = svg('rect', { x: L + band * i, y: T, width: band, height: h, class: 'hit' });
      hover(hit, bucketName(t), series.map((s, k) => [s.name, format(values[i][k] || 0), s.color]).filter((_, k) => values[i][k]));
      root.append(hit);
    });
    plot.append(root);
  });
}

function loadsChart() {
  const { from, to, loads } = data;
  const models = data.known_models.filter(m => loads.some(l => l.model === m));
  const end = l => l.ended ?? Date.now() / 1000;
  const facts = l => [['loaded for', dur(end(l) - l.started)], ['time to load', l.ready ? dur(l.ready - l.started) : 'did not finish'],
    ['context', full(l.ctx)], ['parallel slots', full(l.slots)]];
  card('c-loads', 'Models in memory', 'When each model was loaded', [], {
    cols: ['Model', 'Loaded', 'Unloaded', 'Held for', 'Time to load', 'Context'],
    rows: [...loads].reverse().map(l => [label(l.model), when(l.started), l.ended ? when(l.ended) : 'still loaded', dur(end(l) - l.started), l.ready ? dur(l.ready - l.started) : '–', full(l.ctx)]),
  }, plot => {
    const W = Math.max(280, plot.clientWidth), row = 44, H = models.length * row + 26, w = W - 4;
    const x = t => w * (Math.min(Math.max(t, from), to) - from) / (to - from);
    const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H });
    for (const [t, text] of timeTicks(from, to, w)) {
      root.append(svg('line', { x1: x(t), x2: x(t), y1: 0, y2: H - 22, class: 'grid' }));
      if (x(t) > 20 && x(t) < W - 24) root.append(svg('text', { x: x(t), y: H - 6, 'text-anchor': 'middle' }, text));
    }
    models.forEach((m, i) => {
      root.append(svg('text', { x: 0, y: i * row + 14 }, label(m)));
      for (const l of loads.filter(l => l.model === m)) {
        const x0 = x(l.started), bw = Math.max(3, x(end(l)) - x0 - 1);
        root.append(svg('rect', { x: x0, y: i * row + 21, width: bw, height: 12, rx: Math.min(4, bw / 2), fill: modelColor(m) }));
        const hit = svg('rect', { x: x0 - (bw < 16 ? 6 : 0), y: i * row + 15, width: Math.max(bw, 14), height: 24, class: 'hit' });
        hover(hit, `${label(m)}, ${when(l.started)} – ${l.ended ? when(l.ended) : 'now'}`, facts(l));
        root.append(hit);
      }
    });
    plot.append(root);
  });
}

function renderCharts() {
  hideTip();
  const by = new Map(data.series.map(r => [r.t, r])), field = f => t => by.get(t)?.[f] ?? null;
  const per = ', per ' + bucketSize();
  const input = [{ name: 'Cached', color: 'var(--s1)', at: field('cached') }, { name: 'Processed', color: 'var(--s2)', at: field('evaluated') }];
  if (data.totals.unsplit) input.push({ name: 'Cache use unknown', color: 'var(--other)', at: field('unsplit') });
  timeChart('c-input', 'Input tokens', 'Prompt tokens reused from cache or processed' + per, input);
  timeChart('c-output', 'Output tokens', 'Generated tokens, including reasoning' + per + (data.totals.uncounted ? `. ${uncounted(data.totals.uncounted)}: LM Studio gave no output count` : ''), [{ name: 'Output', color: 'var(--s1)', at: field('output') }]);

  const counts = new Map(data.by_model.map(r => [r.t + '|' + r.model, r.n]));
  const present = data.known_models.filter(m => data.models.some(x => x.model === m));
  const shown = present.filter(m => data.known_models.indexOf(m) < 6), rest = present.filter(m => !shown.includes(m));
  const series = shown.map(m => ({ name: label(m), color: modelColor(m), at: t => counts.get(t + '|' + m) ?? null }));
  if (rest.length) series.push({ name: 'Other models', color: 'var(--other)', at: t => rest.reduce((a, m) => a + (counts.get(t + '|' + m) || 0), 0) || null });
  timeChart('c-requests', 'Requests', 'Finished requests by model' + per, series);
  timeChart('c-speed', 'Generation speed', 'Output tokens per second within a request, averaged by tokens' + per, [{ name: 'Speed', color: 'var(--s1)', at: field('tps') }], { format: tps, line: true });
  loadsChart();
}

// ---------- tiles and tables ----------
function renderTiles() {
  const t = data.totals, known = (t.cached || 0) + (t.evaluated || 0);
  const tiles = [
    ['Requests', num(t.requests), t.cancelled ? `${full(t.cancelled)} cancelled` : 'none cancelled'],
    ['Input tokens', num(known + (t.unsplit || 0)), `${num(t.evaluated || 0)} processed`],
    ['Served from cache', pct(t.cached, known), `${num(t.cached || 0)} tokens`],
    ['Output tokens', num(t.output || 0), [t.reasoning ? `at least ${num(t.reasoning)} reasoning` : 'reasoning not reported', t.uncounted && uncounted(t.uncounted)].filter(Boolean).join(' · ')],
    ['Generation speed', tps(t.tps), `prompts at ${tps(t.prompt_tps)}`],
    ['Busy', pct(t.busy, data.to - data.from), `${dur(t.busy)} with a request running`],
  ];
  $('tiles').replaceChildren(...tiles.map(([name, value, sub]) => el('div', { className: 'card tile' },
    el('p', { textContent: name }), el('p', { className: 'value', textContent: value }), el('p', { textContent: sub }))));
}

function renderModels() {
  const used = new Map(data.models.map(m => [m.model, m]));
  const listed = (live?.api.models || []).filter(m => !state.model || m.key === state.model);
  const rows = listed.map(m => ({ key: m.key, name: m.display_name, info: m, use: used.get(m.key) }));
  for (const [key, use] of used) if (!listed.some(m => m.key === key)) rows.push({ key, name: key, use });
  rows.sort((a, b) => (b.info?.loaded_instances.length || 0) - (a.info?.loaded_instances.length || 0)
    || (b.use?.requests || 0) - (a.use?.requests || 0) || a.name.localeCompare(b.name));
  const cols = ['Model', 'State', 'Size', 'Format', 'Max context', 'Requests', 'Input', 'Cached', 'Output', 'Speed', 'Last used'];
  $('models').replaceChildren(
    el('thead', {}, el('tr', {}, ...cols.map((c, i) => el('th', { textContent: c, className: i > 1 && i !== 3 && i < 10 ? 'num' : '' })))),
    el('tbody', {}, ...rows.map(({ key, name, info: m, use: u }) => {
      const loaded = m?.loaded_instances.length, known = u ? (u.cached || 0) + (u.evaluated || 0) : 0;
      const td = (text, n) => el('td', { textContent: text, className: n ? 'num' : '' });
      const cell = td(name); cell.title = key;
      const out = td(u?.uncounted ? (u.output == null ? 'not reported' : 'at least ' + num(u.output)) : num(u?.output), 1);
      if (u?.uncounted) out.title = `${uncounted(u.uncounted)}: LM Studio gave no output count`;
      return el('tr', {}, cell,
        el('td', {}, el('span', { className: 'dot' + (loaded ? ' good' : '') }), !m ? 'Not listed' : loaded ? ['Loaded', engines(m)].filter(Boolean).join(' · ') : 'Available'),
        td(m ? gb(m.size_bytes) : '–', 1), td(m ? [m.format.toUpperCase(), m.quantization?.name].filter(Boolean).join(' ') : '–'),
        td(full(m?.max_context_length), 1), td(u ? full(u.requests) : '–', 1), td(u ? num(known + (u.unsplit || 0)) : '–', 1),
        td(u ? pct(u.cached, known) : '–', 1), out, td(tps(u?.tps), 1), td(when(u?.last_used)));
    })));
}

const COLS = [['ended', 'Finished'], [null, 'Model'], ['messages', 'Messages', 1], ['prompt', 'Input', 1], ['cached', 'Cached', 1],
  ['output', 'Output', 1], ['tps', 'Speed', 1], ['duration', 'Duration', 1], [null, 'Status']];
let page = null;
function renderRequests() {
  const head = el('tr', {}, ...COLS.map(([key, name, n]) => {
    const th = el('th', { className: n ? 'num' : '' });
    if (!key) { th.textContent = name; return th; }
    const on = state.sort === key;
    if (on) th.setAttribute('aria-sort', state.dir === 'asc' ? 'ascending' : 'descending');
    th.append(el('button', { textContent: name + (on ? (state.dir === 'asc' ? ' ↑' : ' ↓') : ''), onclick: () => {
      state.dir = on && state.dir === 'desc' ? 'asc' : 'desc'; state.sort = key; state.offset = 0; loadRequests();
    } }));
    return th;
  }));
  const body = el('tbody');
  for (const r of page.rows) {
    const open = state.open.has(r.id), td = (t, n) => el('td', { textContent: t, className: n ? 'num' : '' });
    const btn = el('button', { className: 'toggle', textContent: (open ? '▾ ' : '▸ ') + fmt(r.ended, { ...MD, hour: 'numeric', minute: '2-digit', second: '2-digit' }) });
    btn.setAttribute('aria-expanded', open);
    body.append(el('tr', { className: 'r', onclick: () => { open ? state.open.delete(r.id) : state.open.add(r.id); renderRequests(); } },
      el('td', {}, btn), td(label(r.model)), td(full(r.messages), 1), td(full(r.prompt), 1),
      td(r.cached == null ? '–' : pct(r.cached, r.prompt), 1), td(full(r.output), 1), td((r.tps && r.engine === 'mlx' ? '≈ ' : '') + tps(r.tps), 1), td(dur(r.duration), 1),
      td(r.status === 'ok' ? 'Completed' : 'Cancelled')));
    if (!open) continue;
    const facts = [['Cached input', full(r.cached)], ['Processed input', full(r.evaluated)],
      ['Prompt processing', r.prompt_ms == null ? '–' : dur(r.prompt_ms / 1000)], ['Generation', r.eval_ms == null ? '–' : dur(r.eval_ms / 1000)],
      ['Reasoning tokens', r.reasoning == null ? 'not reported' : full(r.reasoning)], ['Finish reason', r.finish || 'not reported'],
      ['Waited for a slot', r.received == null ? '–' : dur(Math.max(0, r.started - r.received))],
      ['Engine', engine(r.engine) || '–'],
      ['Source', r.source === 'api' ? r.endpoint + (r.stream ? ', streamed' : '') : 'LM Studio app or CLI'],
      ['Raw request in log', r.file ? `${r.file} at byte ${full(r.req_off)}` : '–']];
    body.append(el('tr', { className: 'detail' }, el('td', { colSpan: COLS.length }, el('dl', {}, ...facts.map(([k, v]) =>
      el('div', {}, el('dt', { textContent: k }), el('dd', { textContent: v })))))));
  }
  if (!page.rows.length) body.append(el('tr', {}, el('td', { colSpan: COLS.length, className: 'empty', textContent: 'No requests match' })));
  $('requests').replaceChildren(el('thead', {}, head), body);
  $('page').textContent = page.total ? `${full(state.offset + 1)}–${full(state.offset + page.rows.length)} of ${full(page.total)}` : '';
  $('prev').disabled = !state.offset;
  $('next').disabled = state.offset + PAGE >= page.total;
}

function renderNow() {
  const { api, active, queued, backfilling, error, last_log, now, backup } = live;
  const s = $('server');
  s.replaceChildren(el('span', { className: 'dot ' + (api.up ? 'good' : api.up === false ? 'critical' : '') }),
    api.up ? `Server running on port ${api.port}` : api.up === false ? `Server not responding on port ${api.port}` : 'Checking server',
    backfilling ? ` · reading ${backfilling}` : last_log ? ` · last log ${when(last_log)}` : '', error ? ` · log reader error: ${error}` : '',
    backup.error ? ` · backup failed: ${backup.error}` : backup.last ? ` · last backup ${fmt(backup.last, MD)}` : '');
  const cards = [];
  const loaded = api.models.flatMap(m => m.loaded_instances.map(i => [m, i]));
  for (const [m, inst] of loaded) {
    const mine = active.filter(a => a.model === inst.id || a.model === m.key);
    const speed = mine.reduce((a, t) => a + (t.tps || 0), 0), cfg = inst.config || {};
    cards.push(el('div', { className: 'card loaded' }, el('h3', { textContent: m.display_name }),
      el('p', { className: 'facts', textContent: [engine(inst.engine), gb(m.size_bytes), m.quantization?.name, cfg.context_length && full(cfg.context_length) + ' context',
        mine.length ? `${mine.length}${cfg.parallel ? ' of ' + cfg.parallel : ''} slots busy` : 'idle', speed ? tps(speed) + ' total' : ''].filter(Boolean).join(' · ') }),
      ...mine.map(a => {
        const reading = a.output === 0;
        const what = el('div', {}, reading ? (a.progress ? `Reading prompt, ${Math.round(a.progress * 100)}%` : 'Reading prompt') 
          : a.output == null ? `Generating for ${dur(Math.max(0, Math.round(now - a.generating_since)))}` : `Generating, ${full(a.output)} tokens`,
          a.messages ? el('span', { className: 'muted', textContent: ` · ${full(a.messages)} messages` }) : null);
        if (reading && a.progress) {
          const bar = el('i'); bar.style.width = 100 * a.progress + '%';
          what.append(el('div', { className: 'meter' }, bar));
        }
        return el('div', { className: 'slot' }, el('span', { className: 'muted', textContent: a.slot == null ? engine(inst.engine) || 'MLX' : 'Slot ' + a.slot }), what,
          el('span', { textContent: reading || a.tps == null ? '' : tps(a.tps) }), el('span', { className: 'muted', textContent: dur(Math.max(0, Math.round(now - a.started))) }));
      })));
  }
  if (!cards.length) cards.push(el('div', { className: 'card muted', textContent: 'No models loaded' }));
  if (queued) cards.push(el('div', { className: 'card muted', textContent: `${queued} waiting for a slot` }));
  $('now').replaceChildren(...cards);
}

// ---------- loading ----------
function scope() {
  const secs = RANGES.find(r => r[0] === state.range)[1];
  return { from: secs ? Date.now() / 1000 - secs : '', model: state.model };
}
async function loadRequests() {
  const mine = ++reqSeq;
  const p = await get('/api/requests', { ...scope(), status: state.status, sort: state.sort, dir: state.dir, offset: state.offset, limit: PAGE });
  if (mine !== reqSeq) return;
  page = p;
  if (!p.rows.length && p.total && state.offset) { state.offset = 0; return loadRequests(); }
  renderRequests();
}
function fail(e) { $('server').replaceChildren(el('span', { className: 'dot critical' }), 'Dashboard server not reachable: ' + e.message); }
async function refresh(quiet) {
  const mine = ++seq;
  if (!quiet) $('scoped').classList.add('loading');
  try {
    const d = await get('/api/stats', scope());
    if (mine !== seq) return;
    data = d;
    const opts = [...new Set([...data.known_models, state.model].filter(Boolean))];
    if ($('model').options.length !== opts.length + 1) {
      $('model').replaceChildren(el('option', { value: '', textContent: 'All models' }), ...opts.map(m => el('option', { value: m, textContent: label(m) })));
    }
    $('model').value = state.model;
    $('span').textContent = `${when(data.from)} – ${when(data.to)}`;
    renderTiles(); renderCharts(); renderModels();
    await loadRequests();
  } catch (e) { fail(e); } finally { if (mine === seq) $('scoped').classList.remove('loading'); }
}
function changed() {
  state.offset = 0;
  history.replaceState(null, '', '#' + new URLSearchParams({ range: state.range, ...(state.model && { model: state.model }) }));
  for (const b of $('ranges').children) b.setAttribute('aria-pressed', b.textContent === state.range);
  refresh();
}
async function tick() {
  if (!document.hidden) {
    try {
      const was = live;
      live = await get('/api/live');
      renderNow();
      const catalog = l => JSON.stringify(l?.api.models.map(m => [m.key, m.loaded_instances.map(i => i.engine)]));
      if (data && (was?.backfilling && !live.backfilling || catalog(was) !== catalog(live))) { $('model').replaceChildren(); refresh(true); }
    } catch (e) { fail(e); }
  }
  setTimeout(tick, 2000);
}

$('ranges').append(...RANGES.map(([name]) => el('button', { textContent: name, onclick: () => { state.range = name; changed(); } })));
$('model').onchange = e => { state.model = e.target.value; changed(); };
$('status').onchange = e => { state.status = e.target.value; state.offset = 0; loadRequests().catch(fail); };
$('prev').onclick = () => { state.offset = Math.max(0, state.offset - PAGE); loadRequests().catch(fail); };
$('next').onclick = () => { state.offset += PAGE; loadRequests().catch(fail); };
let resize;
addEventListener('resize', () => { clearTimeout(resize); resize = setTimeout(() => data && renderCharts(), 120); });
// Leave the page alone while someone is reading a tooltip or tabbing through a chart.
setInterval(() => { if (!document.hidden && tip.hidden && !document.activeElement?.closest('svg, table')) refresh(true); }, 15000);
tick().then(changed);
