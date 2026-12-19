// favorites.js — Favoritos: línea + estación (+ sentido opcional), guardados en Supabase.
import { listFavorites, addFavorite, removeFavorite } from './api.js';

let cache = [];
export const getFavorites = () => cache;

export async function loadFavorites() {
  cache = await listFavorites();
  return cache;
}

// sel = {system, lineId, stationId, direction}
const same = (f, s) => f.line_id === s.lineId && f.station_id === s.stationId && (f.direction ?? null) === (s.direction ?? null);
export const isFavorite = (sel) => cache.some((f) => same(f, sel));

export async function toggleFavorite(sel, label) {
  const hit = cache.find((f) => same(f, sel));
  if (hit) {
    await removeFavorite(hit.id);
    cache = cache.filter((f) => f.id !== hit.id);
  } else {
    cache = [...cache, await addFavorite({
      system: sel.system, line_id: sel.lineId, station_id: sel.stationId,
      direction: sel.direction ?? null, label,
    })];
  }
  return cache;
}

export async function deleteFavorite(id) {
  await removeFavorite(id);
  cache = cache.filter((f) => f.id !== id);
}
