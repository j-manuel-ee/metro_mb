// geo.js — Geolocalización y estación más cercana (Haversine). Sin dependencias.
const EARTH_KM = 6371.0088;
const rad = (d) => (d * Math.PI) / 180;

/** Distancia en km entre dos puntos {lat, lon}. */
export function haversineKm(a, b) {
  const dLat = rad(b.lat - a.lat);
  const dLon = rad(b.lon - a.lon);
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(rad(a.lat)) * Math.cos(rad(b.lat)) * Math.sin(dLon / 2) ** 2;
  return 2 * EARTH_KM * Math.asin(Math.min(1, Math.sqrt(h)));
}

const GEO_ERRORS = {
  1: 'Permiso de ubicación denegado. Elige la estación manualmente.',
  2: 'No se pudo determinar tu ubicación.',
  3: 'La ubicación tardó demasiado. Intenta de nuevo.',
};

/** Promesa sobre navigator.geolocation → {lat, lon, accuracy}. Requiere HTTPS o localhost. */
export function getPosition(options = {}) {
  return new Promise((resolve, reject) => {
    if (!('geolocation' in navigator)) return reject(new Error('Tu navegador no soporta geolocalización.'));
    navigator.geolocation.getCurrentPosition(
      (p) => resolve({ lat: p.coords.latitude, lon: p.coords.longitude, accuracy: p.coords.accuracy }),
      (e) => reject(new Error(GEO_ERRORS[e.code] ?? 'Error de ubicación.')),
      { enableHighAccuracy: true, timeout: 10_000, maximumAge: 30_000, ...options },
    );
  });
}

/** Estaciones más cercanas → [{station, km}] ordenadas. Fuerza bruta: el catálogo es chico (<1000). */
export function nearestStations(pos, stations, { system, maxKm = 2, limit = 3 } = {}) {
  return stations
    .filter((s) => !system || s.system === system)
    .map((station) => ({ station, km: haversineKm(pos, station) }))
    .filter((r) => r.km <= maxKm)
    .sort((a, b) => a.km - b.km)
    .slice(0, limit);
}

export const formatDistance = (km) => (km < 1 ? `${Math.max(10, Math.round((km * 1000) / 10) * 10)} m` : `${km.toFixed(1)} km`);
