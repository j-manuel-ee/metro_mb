// eta.js — Presentación de tiempos. Dos mundos distintos, a propósito:
//   · Metrobús: estimación a partir de posiciones de unidades (datos abiertos), con su desfase.
//   · Metro: SOLO intervalos por franja horaria; no se finge telemetría de trenes.
import { ETA, TZ, METRO_HOURS, METRO_BANDS_FALLBACK, HOLIDAYS } from './config.js';

// ---------- Metrobús ----------
/** Ajusta lo guardado por el worker al "ahora" del navegador.
 *  El worker guardó eta_s medido en fetched_at; aquí se descuenta el tiempo transcurrido. */
export function adjustMbArrivals(row, now = Date.now()) {
  if (!row) return { items: [], lagS: null, level: 'nodata' };
  const sinceFetchS = (now - Date.parse(row.fetched_at)) / 1000;
  const items = (row.arrivals ?? [])
    .map((a) => ({ vehicleId: a.vehicle_id, etaS: a.eta_s - sinceFetchS, lagS: (a.data_age_s ?? 0) + sinceFetchS }))
    .filter((a) => a.etaS > -30)                 // ya pasó
    .sort((x, y) => x.etaS - y.etaS);
  const lagS = items.length ? Math.min(...items.map((i) => i.lagS)) : sinceFetchS;
  const level = lagS > ETA.staleMaxS ? 'stale' : lagS > ETA.staleWarnS ? 'warn' : 'ok';
  return { items: level === 'stale' ? [] : items, lagS, level };
}

export function describeEta({ etaS }) {
  if (etaS <= ETA.arrivingS) return { big: 'Llegando', unit: '', short: 'llegando' };
  const min = Math.max(1, Math.round(etaS / 60));
  return { big: `≈ ${min}`, unit: 'min', short: `≈ ${min} min` };
}

const fmtSpan = (s) => (s < 90 ? `${Math.round(s)} s` : `${Math.round(s / 60)} min`);

/** Siempre visible junto a un tiempo del Metrobús. */
export function lagNote(lagS) {
  const cadence = `la fuente se refresca cada ~${ETA.sourceRefreshS} s`;
  return lagS == null
    ? `Datos abiertos con desfase natural (${cadence}). Sin medición reciente.`
    : `Datos abiertos con ~${fmtSpan(lagS)} de desfase (${cadence}). Tiempos aproximados.`;
}

// ---------- Metro ----------
/** Hora y tipo de día en CDMX, sin depender de la zona horaria del teléfono. */
export function cdmxClock(date = new Date()) {
  const p = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
    timeZone: TZ, year: 'numeric', month: '2-digit', day: '2-digit',
    weekday: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  }).formatToParts(date).map((x) => [x.type, x.value]));
  const dow = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'].indexOf(p.weekday);
  const iso = `${p.year}-${p.month}-${p.day}`;
  const dayType = dow === 0 || HOLIDAYS.includes(iso) ? 'sunday_holiday' : dow === 6 ? 'saturday' : 'weekday';
  return { minutes: (Number(p.hour) % 24) * 60 + Number(p.minute), dayType };
}

const hhmm = (m) => `${String(Math.floor(m / 60) % 24).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;

/** Intervalo estimado para una línea del Metro ahora mismo. Prioriza service_intervals de la BD. */
export function metroSchedule(date, dbIntervals, lineId) {
  const { minutes, dayType } = cdmxClock(date);
  const [open, close] = METRO_HOURS[dayType];
  if (minutes < open) return { open: false, headline: 'Fuera de horario', detail: `El servicio de hoy inicia a las ${hhmm(open)}.` };
  if (minutes >= close) return { open: false, headline: 'Servicio terminado por hoy', detail: 'Consulta el horario de mañana.' };

  const own = (dbIntervals ?? []).filter((b) => b.line_id === lineId && b.day_type === dayType);
  const bands = own.length ? own : METRO_BANDS_FALLBACK.filter((b) => b.day_type === dayType);
  const band = bands.find((b) => minutes >= b.start_min && minutes < b.end_min);
  if (!band) return { open: true, headline: 'Intervalo no disponible', detail: 'No hay franja configurada para esta hora.' };

  const lo = Math.round(band.min_interval_s / 60);
  const hi = Math.round(band.max_interval_s / 60);
  return {
    open: true,
    headline: `Un tren cada ${lo} a ${hi} min`,
    detail: own.length ? 'Intervalo por franja horaria.' : 'Intervalo de ejemplo: aún no hay franjas cargadas en la base.',
  };
}
