// app.js — Orquestador: estado, eventos y render. La lógica vive en los otros módulos.
// Todo el texto externo (avisos, nombres) se inserta con textContent: nunca innerHTML.
import { ensureSession, loadCatalog, getEta, getLineStatus, getActiveAlerts, savePrefs } from './api.js';
import { getPosition, nearestStations, formatDistance } from './geo.js';
import { adjustMbArrivals, describeEta, lagNote, metroSchedule } from './eta.js';
import { KIND_LABEL, alertScope, matchesSelection, primeSeen, startAlertWatcher, requestNotifyPermission } from './alerts.js';
import { loadFavorites, getFavorites, isFavorite, toggleFavorite, deleteFavorite } from './favorites.js';
import { ETA, GEO } from './config.js';

const $ = (id) => document.getElementById(id);

/** Crea un elemento. Claves especiales: class, text, vars (variables CSS), onXxx (eventos). */
function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === 'class') n.className = v;
    else if (k === 'text') n.textContent = v;
    else if (k === 'vars') Object.entries(v).forEach(([p, val]) => n.style.setProperty(p, val));
    else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v);
  }
  n.append(...kids.filter(Boolean));
  return n;
}

const state = {
  catalog: null,
  ix: null,                                    // índices en memoria (ver buildIndex)
  sel: JSON.parse(localStorage.getItem('sel.v1') ?? 'null')
       ?? { system: 'metrobus', lineId: null, stationId: null, direction: 0 },
  alerts: [],
  lineStatus: new Map(),
};

// ---------- Índices del catálogo ----------
function buildIndex(cat) {
  const lines = new Map(cat.lines.map((l) => [l.id, l]));
  const stations = new Map(cat.stations.map((s) => [s.id, s]));
  const byLine = new Map(), linesOf = new Map(), heads = new Map();
  const push = (m, k, v) => (m.get(k) ?? m.set(k, []).get(k)).push(v);
  for (const ls of [...cat.lineStations].sort((a, b) => a.seq - b.seq)) {
    const st = stations.get(ls.station_id);
    if (!st) continue;
    push(byLine, ls.line_id, st);
    push(linesOf, ls.station_id, ls.line_id);
  }
  for (const d of cat.directions) (heads.get(d.line_id) ?? heads.set(d.line_id, {}).get(d.line_id))[d.direction] = d.headsign;
  return { lines, stations, byLine, linesOf, heads };
}

/** Deja la selección siempre válida (línea del sistema, estación de esa línea, sentido existente). */
function normalizeSelection() {
  const { ix, catalog, sel } = state;
  const inSystem = catalog.lines.filter((l) => l.system === sel.system);
  if (ix.lines.get(sel.lineId)?.system !== sel.system) sel.lineId = inSystem[0]?.id ?? null;
  const sts = ix.byLine.get(sel.lineId) ?? [];
  if (!sts.some((s) => s.id === sel.stationId)) sel.stationId = sts[0]?.id ?? null;
  const heads = ix.heads.get(sel.lineId) ?? {};
  if (!(sel.direction in heads)) sel.direction = Number(Object.keys(heads)[0] ?? 0);
}

function commitSelection() {
  if (!state.ix) return;          // catálogo sin cargar o vacío: los botones no deben romper nada
  normalizeSelection();
  localStorage.setItem('sel.v1', JSON.stringify(state.sel));
  renderPicker();
  renderEta();
  renderAlerts();
}

// ---------- Selectores ----------
const fillSelect = (sel, rows, value) => {
  sel.replaceChildren(...rows.map(([v, t]) => el('option', { value: v, text: t })));
  if (value != null) sel.value = String(value);
};

function renderPicker() {
  const { catalog, ix, sel } = state;
  document.querySelectorAll('[data-system]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.system === sel.system)));
  fillSelect($('sel-line'), catalog.lines.filter((l) => l.system === sel.system)
    .map((l) => [l.id, `${l.short_name}: ${l.long_name}`]), sel.lineId);
  fillSelect($('sel-station'), (ix.byLine.get(sel.lineId) ?? []).map((s) => [s.id, s.name]), sel.stationId);
  const heads = ix.heads.get(sel.lineId) ?? {};
  fillSelect($('sel-dir'), Object.entries(heads).map(([d, h]) => [d, `Hacia ${h}`]), sel.direction);
}

function pickStation(station) {
  const here = (state.ix.linesOf.get(station.id) ?? []).filter((id) => state.ix.lines.get(id)?.system === state.sel.system);
  state.sel.lineId = here.includes(state.sel.lineId) ? state.sel.lineId : here[0];
  state.sel.stationId = station.id;
  commitSelection();
}

// ---------- Estación más cercana ----------
async function onGeo() {
  if (!state.catalog) return;
  const list = $('nearest');
  list.replaceChildren(el('li', { class: 'empty', text: 'Buscando tu ubicación…' }));
  try {
    const pos = await getPosition();
    const near = nearestStations(pos, state.catalog.stations, { system: state.sel.system, maxKm: GEO.maxKm, limit: GEO.maxResults });
    if (!near.length) return list.replaceChildren(el('li', { class: 'empty', text: `No hay estaciones a menos de ${GEO.maxKm} km.` }));
    list.replaceChildren(...near.map(({ station, km }) => {
      const lines = (state.ix.linesOf.get(station.id) ?? []).map((id) => state.ix.lines.get(id)).filter((l) => l?.system === state.sel.system);
      return el('li', { vars: { '--line': lines[0]?.color ?? '#888888' } },
        el('button', { type: 'button', class: 'row', onclick: () => pickStation(station) },
          el('strong', { text: station.name }),
          el('small', { text: `${formatDistance(km)}, línea ${lines.map((l) => l.short_name).join(', ')}` })));
    }));
  } catch (err) {
    list.replaceChildren(el('li', { class: 'lag bad', text: err.message }));
  }
}

// ---------- ETA ----------
let etaToken = 0;   // descarta respuestas viejas si la selección cambió mientras se esperaba

async function renderEta() {
  const token = ++etaToken;
  const { sel, ix } = state;
  const box = $('eta');
  const station = ix.stations.get(sel.stationId);
  const line = ix.lines.get(sel.lineId);
  if (!station || !line) return box.replaceChildren(el('p', { text: 'Elige una línea y una estación, o usa tu ubicación.' }));

  box.style.setProperty('--line', line.color);
  const head = el('div', { class: 'eta-head' }, el('strong', { text: `${station.name}, línea ${line.short_name}` }), favButton());
  const body = sel.system === 'metrobus' ? await metrobusBody() : metroBody(line);
  if (token === etaToken) box.replaceChildren(head, ...body);
}

async function metrobusBody() {
  const { lineId, stationId, direction } = state.sel;
  let rows;
  try { rows = await getEta(stationId); }
  catch { return [el('p', { class: 'lag bad', text: navigator.onLine ? 'No se pudieron cargar los tiempos.' : 'Sin conexión: no hay tiempos en vivo.' })]; }

  const { items, lagS, level } = adjustMbArrivals(rows.find((r) => r.line_id === lineId && r.direction === direction));
  const out = [];
  if (!items.length) {
    const msg = { nodata: 'Aún no hay datos de unidades para esta estación.', stale: 'Los datos de unidades están desactualizados.' };
    out.push(el('p', { text: msg[level] ?? 'No hay unidades próximas en este sentido.' }));
  } else {
    const first = describeEta(items[0]);
    out.push(el('p', {}, el('span', { class: 'big', text: first.big }), el('span', { class: 'unit', text: first.unit })));
    if (items.length > 1) out.push(el('p', { text: `Después: ${items.slice(1).map((i) => describeEta(i).short).join(', ')}` }));
  }
  out.push(el('p', { class: `lag ${level}`, text: lagNote(lagS) }));
  return out;
}

function metroBody(line) {
  const sch = metroSchedule(new Date(), state.catalog.intervals, line.id);
  const st = state.lineStatus.get(line.id);
  return [
    el('p', { class: 'big-text', text: sch.headline }),
    el('p', { text: sch.detail }),
    el('p', { text: st ? `Estado: ${KIND_LABEL[st.status]}${st.detail ? `, ${st.detail}` : ''}` : 'Estado operativo: sin información.' }),
    el('p', { class: 'lag', text: 'Estimación por franja horaria. El Metro no publica la posición de sus trenes.' }),
  ];
}

// ---------- Avisos ----------
const ago = (iso) => { const m = Math.round((Date.now() - Date.parse(iso)) / 60000); return m < 1 ? 'ahora' : m < 60 ? `hace ${m} min` : `hace ${Math.round(m / 60)} h`; };

function alertItem(a) {
  return el('li', { class: `alert k-${a.kind}`, vars: { '--line': state.ix.lines.get(a.line_id)?.color ?? 'var(--rule)' } },
    el('strong', { text: `${KIND_LABEL[a.kind]}: ${a.title}` }),
    a.body ? el('span', { text: a.body }) : null,
    el('small', { text: `${alertScope(a, state.ix)}, ${ago(a.updated_at)}` }));
}

function renderAlerts() {
  const empty = (t) => [el('li', { class: 'empty', text: t })];
  const mine = state.alerts.filter((a) => matchesSelection(a, state.sel));
  $('alerts-selected').replaceChildren(...(mine.length ? mine.map(alertItem) : empty('Sin avisos activos en las fuentes conectadas.')));
  const all = [...state.alerts].sort((a, b) => b.severity - a.severity || Date.parse(b.updated_at) - Date.parse(a.updated_at));
  $('alerts-all').replaceChildren(...(all.length ? all.map(alertItem) : empty('Sin avisos activos en las fuentes conectadas.')));
}

function onAlertChange(a, type) {
  state.alerts = state.alerts.filter((x) => x.id !== a.id);
  if (type !== 'DELETE' && a.status === 'active') state.alerts.push(a);
  renderAlerts();
  refreshLineStatus();
}

const refreshAlerts = async () => { try { state.alerts = await getActiveAlerts(); renderAlerts(); } catch (e) { console.warn('avisos', e); } };
const refreshLineStatus = async () => {
  try { state.lineStatus = new Map((await getLineStatus()).map((r) => [r.line_id, r])); if (state.sel.system === 'metro') renderEta(); }
  catch (e) { console.warn('estado', e); }
};

// ---------- Favoritos ----------
const selKey = () => ({ ...state.sel });
const favLabel = () => `${state.ix.stations.get(state.sel.stationId)?.name} (línea ${state.ix.lines.get(state.sel.lineId)?.short_name})`;

function favButton() {
  const on = isFavorite(selKey());
  return el('button', {
    type: 'button', class: 'star', 'aria-pressed': String(on), text: on ? '★' : '☆',
    'aria-label': on ? 'Quitar de favoritos' : 'Guardar en favoritos',
    onclick: async (e) => {
      e.currentTarget.disabled = true;
      try { await toggleFavorite(selKey(), favLabel()); } catch { banner('No se pudo actualizar favoritos.'); }
      renderEta(); renderFavs();
    },
  });
}

function renderFavs() {
  const rows = getFavorites().map((f) => {
    const st = state.ix.stations.get(f.station_id), ln = state.ix.lines.get(f.line_id);
    if (!st || !ln) return null;
    const dir = f.direction != null ? `, hacia ${state.ix.heads.get(ln.id)?.[f.direction] ?? 'un sentido'}` : '';
    return el('li', { vars: { '--line': ln.color } },
      el('strong', { text: st.name }), el('small', { text: `Línea ${ln.short_name}${dir}` }),
      el('div', { class: 'fav-actions' },
        el('button', { type: 'button', class: 'link', text: 'Ver tiempos', onclick: () => {
          Object.assign(state.sel, { system: f.system, lineId: f.line_id, stationId: f.station_id, direction: f.direction ?? state.sel.direction });
          commitSelection(); showView('home');
        } }),
        el('button', { type: 'button', class: 'link', text: 'Quitar', onclick: async () => { await deleteFavorite(f.id); renderFavs(); renderEta(); } })));
  }).filter(Boolean);
  $('favs').replaceChildren(...(rows.length ? rows : [el('li', { class: 'empty', text: 'Aún no tienes favoritos. Toca ☆ en una estación.' })]));
}

// ---------- Vistas, avisos de UI y service worker ----------
function showView(name) {
  for (const v of ['home', 'alerts', 'favs']) $(`view-${v}`).hidden = v !== name;
  document.querySelectorAll('.tabbar button').forEach((b) => b.setAttribute('aria-current', b.dataset.view === name ? 'page' : 'false'));
}

const notes = new Set();   // varios avisos de arranque pueden coexistir (sesión, catálogo…)
function banner(text) { notes.add(text); const b = $('banner'); b.textContent = [...notes].join(' '); b.hidden = false; }
const updateConn = () => { $('conn').hidden = navigator.onLine; };

async function registerSW() {
  if (!('serviceWorker' in navigator)) return;
  try {
    await navigator.serviceWorker.register('sw.js');
    navigator.serviceWorker.addEventListener('message', (e) => { if (e.data?.type === 'open-alerts') showView('alerts'); });
  } catch (err) { console.warn('service worker', err); }
}

// ---------- Plano de red (bajo demanda + zoom) ----------
const SYSTEM_MAPS = {
  metrobus: {
    label: 'Plano Metrobús',
    src: 'maps/metrobus.webp',
  },
  metro: {
    label: 'Plano Metro',
    src: 'maps/metro.webp',
  },
};

let mapZoom = 1;
const MAP_ZOOM_MIN = 1;
const MAP_ZOOM_MAX = 4;
const MAP_ZOOM_STEP = 0.5;

function syncMapZoom() {
  const stage = $('map-stage');
  const img = $('map-img');
  const resetBtn = $('btn-zoom-reset');
  if (!stage || !img) return;

  if (mapZoom > 1 && img.naturalWidth && img.naturalHeight) {
    const vp = $('map-viewport');
    const pad = 16;
    const availW = Math.max(120, (vp?.clientWidth ?? 320) - pad);
    const availH = Math.max(120, (vp?.clientHeight ?? 320) - pad);
    const ratio = Math.min(availW / img.naturalWidth, availH / img.naturalHeight, 1);
    const baseW = Math.round(img.naturalWidth * ratio);
    const baseH = Math.round(img.naturalHeight * ratio);

    stage.style.setProperty('--base-w', `${baseW}px`);
    stage.style.setProperty('--base-h', `${baseH}px`);
    stage.style.setProperty('--zoom', String(mapZoom));
    stage.classList.add('is-zoomed');
  } else {
    mapZoom = 1;
    stage.classList.remove('is-zoomed');
    stage.style.removeProperty('--base-w');
    stage.style.removeProperty('--base-h');
    stage.style.removeProperty('--zoom');
  }

  if (resetBtn) resetBtn.textContent = `${Math.round(mapZoom * 100)}%`;
}

function setMapZoom(next) {
  mapZoom = Math.min(MAP_ZOOM_MAX, Math.max(MAP_ZOOM_MIN, Number(next.toFixed(2))));
  syncMapZoom();
}

function openMapModal() {
  const modal = $('map-modal');
  const img = $('map-img');
  const title = $('map-title');
  const ctx = $('map-context');
  if (!modal || !img) return;

  const sys = state.sel.system;
  const cfg = SYSTEM_MAPS[sys] ?? SYSTEM_MAPS.metrobus;
  const line = state.ix?.lines.get(state.sel.lineId);
  const station = state.ix?.stations.get(state.sel.stationId);

  title.textContent = cfg.label;
  ctx.textContent = [
    line ? `Línea ${line.short_name}` : null,
    station ? station.name : null,
  ].filter(Boolean).join(' · ') || 'Consulta de red';

  mapZoom = 1;
  img.alt = `${cfg.label} CDMX`;
  if (img.getAttribute('src') !== cfg.src) {
    img.src = cfg.src;
  } else {
    syncMapZoom();
  }

  modal.hidden = false;
}

function closeMapModal() {
  const modal = $('map-modal');
  if (modal) modal.hidden = true;
}

function wireUi() {
  document.querySelectorAll('[data-system]').forEach((b) => b.addEventListener('click', () => { state.sel.system = b.dataset.system; state.sel.lineId = null; commitSelection(); }));
  document.querySelectorAll('.tabbar button').forEach((b) => b.addEventListener('click', () => showView(b.dataset.view)));
  $('sel-line').addEventListener('change', (e) => { state.sel.lineId = e.target.value; state.sel.stationId = null; commitSelection(); });
  $('sel-station').addEventListener('change', (e) => { state.sel.stationId = e.target.value; commitSelection(); });
  $('sel-dir').addEventListener('change', (e) => { state.sel.direction = Number(e.target.value); commitSelection(); });
  $('btn-geo').addEventListener('click', onGeo);
  $('btn-notify').addEventListener('click', async () => {
    const r = await requestNotifyPermission();
    $('btn-notify').hidden = r === 'granted';
    if (r === 'granted') savePrefs({ notify_enabled: true }).catch(() => {});
    else banner('No se concedió el permiso de notificaciones.');
  });
  $('btn-notify').hidden = !('Notification' in window) || Notification.permission === 'granted';
  window.addEventListener('online', updateConn);
  window.addEventListener('offline', updateConn);
  updateConn();

  $('btn-map')?.addEventListener('click', openMapModal);
  $('btn-close-map')?.addEventListener('click', closeMapModal);
  $('btn-zoom-in')?.addEventListener('click', () => setMapZoom(mapZoom + MAP_ZOOM_STEP));
  $('btn-zoom-out')?.addEventListener('click', () => setMapZoom(mapZoom - MAP_ZOOM_STEP));
  $('btn-zoom-reset')?.addEventListener('click', () => setMapZoom(1));
  $('map-img')?.addEventListener('load', syncMapZoom);
  $('map-modal')?.addEventListener('click', (e) => {
    if (e.target === e.currentTarget) closeMapModal();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !$('map-modal')?.hidden) closeMapModal();
  });
  window.addEventListener('resize', () => {
    if (!$('map-modal')?.hidden) syncMapZoom();
  });
}

// ---------- Arranque ----------
async function boot() {
  registerSW();
  wireUi();
  try { await ensureSession(); }
  catch (err) { console.warn('sesión anónima', err); banner('Favoritos desactivados: activa el inicio de sesión anónimo en Supabase.'); }

  try { state.catalog = await loadCatalog(); }
  catch { return banner('No se pudo cargar el catálogo. Revisa SUPABASE_URL/KEY en js/config.js.'); }
  if (!state.catalog.lines.length) return banner('El catálogo está vacío: importa líneas y estaciones (ver 001_schema.sql).');

  state.ix = buildIndex(state.catalog);
  normalizeSelection();
  renderPicker();

  await Promise.allSettled([loadFavorites(), refreshAlerts(), refreshLineStatus()]);
  primeSeen(state.alerts);                          // lo ya activo no dispara notificaciones
  startAlertWatcher({ getFavorites, onChange: onAlertChange });

  renderAlerts(); renderFavs(); renderEta();
  setInterval(() => { if (!document.hidden) renderEta(); }, ETA.pollMs);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { renderEta(); refreshAlerts(); } });
  if (location.hash === '#alerts') showView('alerts');
}

boot();