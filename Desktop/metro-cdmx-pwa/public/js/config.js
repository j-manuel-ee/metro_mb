// config.js — Constantes de la PWA. Aquí NO van secretos.
// La anon/publishable key es pública por diseño: la protege RLS (ver 001_schema.sql).
// NUNCA pegues aquí la service_role / secret key.
export const SUPABASE_URL = 'https://pgbgitgvtbzmpobsfigy.supabase.co';   // local · en la nube: https://<ref>.supabase.co
export const SUPABASE_ANON_KEY = 'sb_publishable_aOL_cDGnDOR07Ad3aJpxXg_Z95Owfow';

export const TZ = 'America/Mexico_City';
export const GEO = { maxKm: 2, maxResults: 3 };

export const ETA = {
  pollMs: 20_000,       // refresco de la vista mientras la app está visible
  arrivingS: 45,        // por debajo de esto se muestra "Llegando"
  staleWarnS: 120,      // desfase a partir del cual se avisa en ámbar
  staleMaxS: 600,       // más viejo que esto: se descarta como "desactualizado"
  sourceRefreshS: 30,   // cadencia nominal de la fuente (ajústala a la real)
};

// Metro — horario de servicio, minutos desde 00:00 [abre, cierra].
// Valores habituales; verifícalos en metro.cdmx.gob.mx.
export const METRO_HOURS = { weekday: [300, 1440], saturday: [360, 1440], sunday_holiday: [420, 1440] };
export const HOLIDAYS = [];   // 'YYYY-MM-DD' de días festivos que operan como domingo

// Metro — franjas e intervalos de RESPALDO si la tabla service_intervals está vacía.
// ⚠ VALORES DE EJEMPLO, no oficiales. Cárgalos reales en la BD.
const bands = (day, rows) => rows.map(([a, b, lo, hi]) => (
  { day_type: day, start_min: a, end_min: b, min_interval_s: lo, max_interval_s: hi }));
export const METRO_BANDS_FALLBACK = [
  ...bands('weekday', [[300, 360, 240, 360], [360, 540, 120, 240], [540, 1020, 180, 300],
                       [1020, 1260, 120, 240], [1260, 1440, 240, 420]]),
  ...bands('saturday', [[360, 1440, 210, 360]]),
  ...bands('sunday_holiday', [[420, 1440, 240, 420]]),
];
