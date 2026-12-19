"""config.py — Variables de entorno y parámetros del worker.

Lee `.env` de la raíz del repo (o el entorno del proceso, p. ej. GitHub Actions).
No falla al importar: `db.client()` valida las credenciales cuando se necesitan.
"""
import json
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def _json_env(name: str, default):
    raw = os.getenv(name)
    return json.loads(raw) if raw else default


# --- Supabase -------------------------------------------------------------
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")

# --- Fuentes (PUNTOS DE CONEXIÓN; ver .env.example) -------------------------
HTTP_TIMEOUT_S = 15
GTFS_URL = os.getenv("GTFS_URL", "")
MB_VEHICLES_URL = os.getenv("MB_VEHICLES_URL", "")
MB_VEHICLES_FORMAT = os.getenv("MB_VEHICLES_FORMAT", "ckan")      # ckan | gtfsrt
MB_API_HEADERS = _json_env("MB_API_HEADERS", {})
MB_ALERTS_URL = os.getenv("MB_ALERTS_URL", "")
MB_ALERTS_FORMAT = os.getenv("MB_ALERTS_FORMAT", "gtfsrt")        # gtfsrt | json
METRO_NOTICES_URL = os.getenv("METRO_NOTICES_URL", "")

# Formato 'ckan': nombres de campo del recurso. ⚠ SUPUESTOS: no pude verificar el
# esquema vigente; confróntalos con un registro real y ajusta aquí (no en la lógica).
MB_FIELD_MAP = {
    "vehicle_id": "vehicle_id",
    "route": "trip_route_id",          # debe coincidir con lines.gtfs_route_id
    "lat": "position_latitude",
    "lon": "position_longitude",
    "direction": None,                 # nombre del campo si la fuente trae sentido
    "ts": "date_updated",              # marca de tiempo del registro
}
# Si la fuente trae sentido (direction_id), cómo se traduce al 0/1 de line_directions.
MB_DIRECTION_MAP = {0: 0, 1: 1}

# --- Parámetros del cálculo de ETA (ajústalos con mediciones reales) --------
MB_AVG_SPEED_KMH = 18.0        # velocidad comercial supuesta
MB_DWELL_S = 20                # parada supuesta por estación intermedia
MB_MAX_OFF_ROUTE_M = 350       # más lejos del trazo = unidad fuera de ruta (se ignora)
MB_PASSED_TOL_M = 60           # tolerancia antes de dar una estación por "ya pasada"
MB_MIN_MOVE_M = 40             # desplazamiento mínimo para inferir sentido
MB_TOP_N = 3                   # llegadas guardadas por estación/sentido

# --- Avisos ----------------------------------------------------------------
ALERT_MISS_LIMIT = 3           # ciclos seguidos sin verse antes de dar un aviso por resuelto
ALERT_HEARTBEAT_S = 1800       # cada cuánto se refresca last_seen_at de un aviso sin cambios

# --- Cadencia del bucle (run_worker.py) -------------------------------------
MB_POLL_S = 30
ALERTS_POLL_S = 120
INDEX_REFRESH_S = 6 * 3600