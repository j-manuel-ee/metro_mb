// alerts.js — Avisos: etiquetas, filtros y notificaciones SIN duplicados.
// Cómo se evita repetir: el worker sube `version` solo ante un aviso nuevo o una
// escalada de severidad; aquí se notifica una vez por (id, version) y se guarda en
// localStorage lo ya avisado. La `tag` de la notificación reemplaza en vez de apilar.
import { subscribeAlerts } from './api.js';

export const KIND_LABEL = {
  normal: 'Sin avisos activos', notice: 'Aviso', delay: 'Retrasos',
  slow_running: 'Marcha lenta', partial_service: 'Servicio parcial', station_closed: 'Estación cerrada',
};

/** ¿El aviso aplica a la selección actual {system, lineId, stationId, direction}? */
export function matchesSelection(a, sel) {
  if (a.system !== sel.system) return false;
  if (a.line_id && a.line_id !== sel.lineId) return false;
  if (a.station_id && a.station_id !== sel.stationId) return false;
  if (a.direction != null && sel.direction != null && a.direction !== sel.direction) return false;
  return true;
}

/** Texto de alcance legible: "Línea 3, Hospital General, hacia Tenayuca". */
export function alertScope(a, ix) {
  const line = a.line_id ? ix.lines.get(a.line_id) : null;
  const parts = [line ? `Línea ${line.short_name}` : (a.system === 'metro' ? 'Todo el Metro' : 'Todo el Metrobús')];
  if (a.station_id) parts.push(ix.stations.get(a.station_id)?.name ?? 'estación');
  if (a.direction != null && line) parts.push(`hacia ${ix.heads.get(line.id)?.[a.direction] ?? 'un sentido'}`);
  return parts.join(', ');
}

function appliesToFavorite(a, f) {
  return a.system === f.system
    && (!a.line_id || a.line_id === f.line_id)
    && (!a.station_id || a.station_id === f.station_id)
    && (a.direction == null || f.direction == null || a.direction === f.direction);
}

// ---- Registro local de lo ya notificado: { [alertId]: version } ----
const SEEN_KEY = 'alerts.seen.v1';
const loadSeen = () => { try { return JSON.parse(localStorage.getItem(SEEN_KEY)) ?? {}; } catch { return {}; } };
const saveSeen = (m) => { try { localStorage.setItem(SEEN_KEY, JSON.stringify(m)); } catch { /* ignorar */ } };

/** Al abrir la app: marca lo ya activo como visto (se muestra en la lista, pero no notifica). */
export function primeSeen(activeAlerts) {
  const seen = {};
  for (const a of activeAlerts) seen[a.id] = a.version;
  saveSeen(seen);
}

export async function requestNotifyPermission() {
  return 'Notification' in window ? Notification.requestPermission() : 'denied';
}

async function notify(a) {
  if (!('Notification' in window) || Notification.permission !== 'granted') return;
  const reg = await navigator.serviceWorker.ready;
  await reg.showNotification(a.title, {
    body: a.body || KIND_LABEL[a.kind],
    tag: `alert-${a.id}`, data: { alertId: a.id }, icon: 'icons/icon-192.png',
  });
}

/** Escucha Realtime. onChange(aviso, tipo) actualiza la UI; la notificación solo sale
 *  para avisos ACTIVOS, de favoritos, cuya versión no se haya notificado ya. */
export function startAlertWatcher({ getFavorites, onChange }) {
  const seen = loadSeen();
  return subscribeAlerts((a, type) => {
    onChange(a, type);
    if (type === 'DELETE' || a.status !== 'active') return;
    if ((seen[a.id] ?? 0) >= a.version) return;                         // misma versión: no repetir
    if (!getFavorites().some((f) => appliesToFavorite(a, f))) return;   // solo lo que sigues
    seen[a.id] = a.version;
    saveSeen(seen);
    notify(a).catch(() => {});
  });
}
