// api.js — Único módulo que habla con Supabase. El resto de la app no conoce tablas.
import { createClient } from 'https://esm.sh/@supabase/supabase-js@2.45.4';
import { SUPABASE_URL, SUPABASE_ANON_KEY } from './config.js';

export const sb = createClient(SUPABASE_URL, SUPABASE_ANON_KEY);

/** Sesión anónima: da un auth.uid() estable para favoritos/preferencias sin registro.
 *  Actívala en Dashboard → Authentication → "Allow anonymous sign-ins". */
export async function ensureSession() {
  const { data } = await sb.auth.getSession();
  if (data.session) return data.session;
  const { data: anon, error } = await sb.auth.signInAnonymously();
  if (error) throw error;
  return anon.session;
}

async function select(table, columns, order) {
  let q = sb.from(table).select(columns);
  if (order) q = q.order(order);
  const { data, error } = await q;
  if (error) throw error;
  return data;
}

// ---------- Catálogo (con caché local de 24 h; sin red se usa lo último guardado) ----------
const CATALOG_KEY = 'catalog.v1';
const CATALOG_TTL_MS = 24 * 3600 * 1000;

function readCatalogCache() {
  try { return JSON.parse(localStorage.getItem(CATALOG_KEY)); } catch { return null; }
}

export async function loadCatalog() {
  const cached = readCatalogCache();
  if (cached?.v?.lines?.length && Date.now() - cached.t < CATALOG_TTL_MS) return cached.v;
  try {
    // Ojo: PostgREST devuelve máx. 1000 filas por consulta; el catálogo cabe de sobra.
    const [lines, stations, lineStations, directions, intervals] = await Promise.all([
      select('lines', 'id,system,short_name,long_name,color,sort_order', 'sort_order'),
      select('stations', 'id,system,name,lat,lon'),
      select('line_stations', 'line_id,station_id,seq'),
      select('line_directions', 'line_id,direction,headsign'),
      select('service_intervals', 'line_id,day_type,start_min,end_min,min_interval_s,max_interval_s'),
    ]);
    const v = { lines, stations, lineStations, directions, intervals };
    if (lines.length) {            // un catálogo vacío no se guarda: tras importar datos seguiría "vacío" 24 h
      try { localStorage.setItem(CATALOG_KEY, JSON.stringify({ t: Date.now(), v })); } catch { /* cuota llena */ }
    }
    return v;
  } catch (err) {
    if (cached) return cached.v;      // catálogo viejo > nada
    throw err;
  }
}

// ---------- Estado en vivo (nunca cacheado por el service worker) ----------
export async function getEta(stationId) {
  const { data, error } = await sb.from('eta_snapshots')
    .select('line_id,direction,arrivals,fetched_at,source_ts').eq('station_id', stationId);
  if (error) throw error;
  return data;
}

export const getLineStatus = () => select('line_status', 'line_id,status,detail,changed_at');

export async function getActiveAlerts() {
  const { data, error } = await sb.from('station_alerts').select('*')
    .eq('status', 'active').order('updated_at', { ascending: false });
  if (error) throw error;
  return data;
}

/** Realtime: onChange(aviso, 'INSERT' | 'UPDATE' | 'DELETE'). Devuelve la función para cancelar. */
export function subscribeAlerts(onChange) {
  const ch = sb.channel('station-alerts')
    .on('postgres_changes', { event: '*', schema: 'public', table: 'station_alerts' },
        (p) => onChange(p.new && p.new.id ? p.new : p.old, p.eventType))
    .subscribe();
  return () => sb.removeChannel(ch);
}

// ---------- Favoritos y preferencias (RLS: solo lo propio) ----------
export const listFavorites = () => select('favorites', 'id,system,line_id,station_id,direction,label', 'created_at');

export async function addFavorite(fav) {       // user_id lo pone la BD (default auth.uid())
  const { data, error } = await sb.from('favorites').insert(fav).select().single();
  if (error) throw error;
  return data;
}

export async function removeFavorite(id) {
  const { error } = await sb.from('favorites').delete().eq('id', id);
  if (error) throw error;
}

export async function savePrefs(patch) {
  const { data: { user } } = await sb.auth.getUser();
  const { error } = await sb.from('user_preferences').upsert({ user_id: user.id, ...patch });
  if (error) throw error;
}