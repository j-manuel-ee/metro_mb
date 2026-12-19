"""fetch_mb.py — Metrobús: posiciones de unidades → ETA aproximado por estación.

Flujo: descarga posiciones → ubica cada unidad sobre el trazo de su línea →
infiere el sentido → calcula cuánto falta para cada estación → guarda en
`eta_snapshots`. HONESTIDAD DEL MODELO: es una estimación (trazo recto entre
estaciones, velocidad supuesta). El desfase del dato se guarda aparte
(`data_age_s`) para que la PWA lo muestre siempre.
"""
from __future__ import annotations

import bisect
import logging
import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

import config
from db import client, fetch_all, report_ok, upsert_chunks
from matcher import StationIndex, haversine_m

log = logging.getLogger("fetch_mb")


@dataclass
class Vehicle:
    vehicle_id: str
    line_id: str
    lat: float
    lon: float
    direction: int | None   # solo si la fuente lo trae
    ts: datetime            # cuándo se midió esta posición (UTC)


# =====================================================================
# PUNTO DE CONEXIÓN #1 — posiciones de unidades del Metrobús
#   · Define MB_VEHICLES_URL y MB_VEHICLES_FORMAT en .env.
#   · 'ckan'  : JSON {"result":{"records":[...]}} → ajusta config.MB_FIELD_MAP.
#   · 'gtfsrt': protobuf GTFS-Realtime (VehiclePosition) → requiere gtfs-realtime-bindings.
#   · Si la API exige registro/llave, ponla en MB_API_HEADERS.
#   · trip_route_id / route_id debe coincidir con lines.gtfs_route_id.
# =====================================================================
def fetch_vehicles(ix: StationIndex, now: datetime) -> list[Vehicle]:
    if not config.MB_VEHICLES_URL:
        raise RuntimeError("Define MB_VEHICLES_URL en .env (ver PUNTO DE CONEXIÓN #1)")
    r = requests.get(config.MB_VEHICLES_URL, headers=config.MB_API_HEADERS, timeout=config.HTTP_TIMEOUT_S)
    r.raise_for_status()
    if config.MB_VEHICLES_FORMAT == "gtfsrt":
        return _parse_gtfsrt(r.content, ix, now)
    return _parse_ckan(r.json(), ix, now)


def _parse_ts(v, fallback: datetime) -> datetime:
    if v in (None, ""):
        return fallback
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000 if v > 1e12 else v, timezone.utc)
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return fallback
    # Sin zona horaria → hora de CDMX (supuesto habitual en datos abiertos locales).
    return (dt if dt.tzinfo else dt.replace(tzinfo=ZoneInfo("America/Mexico_City"))).astimezone(timezone.utc)


def _parse_ckan(payload, ix: StationIndex, now: datetime) -> list[Vehicle]:
    records = payload if isinstance(payload, list) else payload.get("result", {}).get("records", [])
    f, out = config.MB_FIELD_MAP, []
    for rec in records:
        try:
            line_id = ix.line_for_route("metrobus", rec[f["route"]])
            if not line_id:
                continue
            d = rec.get(f["direction"]) if f["direction"] else None
            out.append(Vehicle(
                vehicle_id=str(rec[f["vehicle_id"]]), line_id=line_id,
                lat=float(rec[f["lat"]]), lon=float(rec[f["lon"]]),
                direction=config.MB_DIRECTION_MAP.get(int(d)) if d not in (None, "") else None,
                ts=_parse_ts(rec.get(f["ts"]), now)))
        except (KeyError, TypeError, ValueError):
            continue   # registro incompleto
    return out


def _parse_gtfsrt(raw: bytes, ix: StationIndex, now: datetime) -> list[Vehicle]:
    from google.transit import gtfs_realtime_pb2  # pip install gtfs-realtime-bindings
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(raw)
    feed_ts = datetime.fromtimestamp(feed.header.timestamp, timezone.utc) if feed.header.timestamp else now
    out = []
    for e in feed.entity:
        if not e.HasField("vehicle") or not e.vehicle.HasField("position"):
            continue
        v = e.vehicle
        line_id = ix.line_for_route("metrobus", v.trip.route_id)
        if not line_id:
            continue
        d = v.trip.direction_id if v.trip.HasField("direction_id") else None
        out.append(Vehicle(
            vehicle_id=v.vehicle.id or e.id, line_id=line_id,
            lat=v.position.latitude, lon=v.position.longitude,
            direction=config.MB_DIRECTION_MAP.get(d) if d is not None else None,
            ts=datetime.fromtimestamp(v.timestamp, timezone.utc) if v.timestamp else feed_ts))
    return out


# =====================================================================
# Geometría: la línea como polilínea de estaciones (en orden de seq)
# =====================================================================
@dataclass
class LineGeom:
    line_id: str
    stations: list[dict]
    cum_m: list[float]      # metros acumulados desde la estación 1 (sentido 0 = crece)


def build_geoms(ix: StationIndex) -> dict[str, LineGeom]:
    geoms = {}
    for line_id, sts in ix.line_stations.items():
        if ix.lines[line_id]["system"] != "metrobus" or len(sts) < 2:
            continue
        cum = [0.0]
        for a, b in zip(sts, sts[1:]):
            cum.append(cum[-1] + haversine_m(a["lat"], a["lon"], b["lat"], b["lon"]))
        geoms[line_id] = LineGeom(line_id, sts, cum)
    return geoms


def project(g: LineGeom, lat: float, lon: float) -> tuple[float, float]:
    """(s_m, off_m): metros a lo largo de la línea y distancia lateral al trazo."""
    k, M = math.cos(math.radians(lat)), 111_320.0
    best = (0.0, float("inf"))
    for i in range(len(g.stations) - 1):
        a, b = g.stations[i], g.stations[i + 1]
        ax, ay = (a["lon"] - lon) * M * k, (a["lat"] - lat) * M      # plano local, unidad en el origen
        bx, by = (b["lon"] - lon) * M * k, (b["lat"] - lat) * M
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        t = 0.0 if l2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / l2))
        off = math.hypot(ax + t * dx, ay + t * dy)
        if off < best[1]:
            best = (g.cum_m[i] + t * (g.cum_m[i + 1] - g.cum_m[i]), off)
    return best


def infer_direction(v: Vehicle, s_m: float, prev: dict | None) -> int | None:
    """Sentido: el de la fuente; si no, hacia dónde se movió desde el ciclo anterior."""
    if v.direction is not None:
        return v.direction
    if prev and prev["line_id"] == v.line_id:
        delta = s_m - prev["s_m"]
        if abs(delta) >= config.MB_MIN_MOVE_M:
            return 0 if delta > 0 else 1
        return prev.get("direction")      # casi quieta: conserva el sentido
    return None                           # primera vez que se ve: aún no se sabe


def compute_snapshot(geoms, vehicles, prev_state, fetched_at):
    """→ (filas eta_snapshots, filas vehicle_state, edad mediana del dato en s)."""
    buckets, state_rows, ages = {}, [], []
    for v in vehicles:
        g = geoms.get(v.line_id)
        if not g:
            continue
        s_m, off_m = project(g, v.lat, v.lon)
        if off_m > config.MB_MAX_OFF_ROUTE_M:
            continue                                    # patio, desvío, GPS erróneo
        d = infer_direction(v, s_m, prev_state.get(v.vehicle_id))
        age = max(0.0, (fetched_at - v.ts).total_seconds())
        ages.append(age)
        state_rows.append({"vehicle_id": v.vehicle_id, "line_id": v.line_id, "s_m": round(s_m, 1),
                           "direction": d, "observed_at": fetched_at.isoformat()})
        if d is not None:
            buckets.setdefault((v.line_id, d), []).append((s_m, v, age))

    newest = max((v.ts for v in vehicles), default=None)
    v_mps = config.MB_AVG_SPEED_KMH / 3.6
    rows = []
    for line_id, g in geoms.items():
        for d in (0, 1):
            vs = buckets.get((line_id, d), [])
            for i, st in enumerate(g.stations):
                s_st, cands = g.cum_m[i], []
                for s_v, v, age in vs:
                    dist = (s_st - s_v) if d == 0 else (s_v - s_st)    # metros que le faltan
                    if dist < -config.MB_PASSED_TOL_M:
                        continue                                       # ya pasó esta estación
                    dist = max(dist, 0.0)
                    lo, hi = (s_v, s_st) if d == 0 else (s_st, s_v)
                    between = max(0, bisect.bisect_left(g.cum_m, hi) - bisect.bisect_right(g.cum_m, lo))
                    eta = dist / v_mps + between * config.MB_DWELL_S
                    # La posición ya tiene `age` s de antigüedad: la unidad avanzó desde entonces.
                    cands.append({"vehicle_id": v.vehicle_id, "eta_s": round(max(0.0, eta - age)),
                                  "dist_m": round(dist), "data_age_s": round(age)})
                cands.sort(key=lambda c: c["eta_s"])
                rows.append({"station_id": st["id"], "line_id": line_id, "direction": d,
                             "arrivals": cands[:config.MB_TOP_N], "vehicles_seen": len(vs),
                             "source_ts": newest.isoformat() if newest else None,
                             "fetched_at": fetched_at.isoformat()})
    return rows, state_rows, (round(statistics.median(ages)) if ages else None)


def run(ix: StationIndex, geoms: dict[str, LineGeom]) -> int:
    """Un ciclo completo. Devuelve cuántas unidades se leyeron."""
    fetched_at = datetime.now(timezone.utc)
    vehicles = fetch_vehicles(ix, fetched_at)
    prev = {r["vehicle_id"]: r for r in fetch_all("vehicle_state")}
    eta_rows, state_rows, lag = compute_snapshot(geoms, vehicles, prev, fetched_at)
    upsert_chunks("eta_snapshots", eta_rows, "station_id,line_id,direction")
    upsert_chunks("vehicle_state", state_rows, "vehicle_id")
    client().table("vehicle_state").delete().lt(
        "observed_at", (fetched_at - timedelta(minutes=30)).isoformat()).execute()
    report_ok("metrobus_vehicles", lag)
    log.info("metrobús: %d unidades, %d filas de ETA, edad mediana del dato %s s", len(vehicles), len(eta_rows), lag)
    return len(vehicles)
