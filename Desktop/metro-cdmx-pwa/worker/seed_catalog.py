"""seed_catalog.py — Carga líneas, estaciones, orden y sentidos desde un GTFS estático.

  python worker/seed_catalog.py --list-agencies                       # ¿qué trae el GTFS?
  python worker/seed_catalog.py --system metrobus --dry-run           # solo muestra lo que haría
  python worker/seed_catalog.py --system metrobus                     # escribe en Supabase
  python worker/seed_catalog.py --system metro --intervals            # + intervalos por franja

Requiere aplicar antes supabase/migrations/002_gtfs_ids.sql. Es repetible: vuelve a correrlo
cuando el GTFS se actualice (reemplaza el orden de estaciones de cada línea).

Cómo convierte el GTFS a este modelo
  · LÍNEA     = rutas con el mismo número/letra (ramales y servicios se agrupan).
  · ORDEN     = el patrón de paradas MÁS LARGO del sentido GTFS 0 (así sentido 0 = seq creciente,
                igual que direction_id en GTFS-RT). Ramales no se incluyen (se avisa).
  · ESTACIÓN  = paradas agrupadas por parent_station; si no hay, por mismo nombre a ≤250 m
                (los andenes de cada sentido son paradas distintas pero una sola estación).
  · INTERVALOS (--intervals) = frecuencias programadas (frequencies.txt o salidas de stop_times)
                por hora y tipo de día. Son horarios PROGRAMADOS, no operación en vivo.
"""
from __future__ import annotations

import argparse
import csv
import io
import logging
import re
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import requests

import config
from matcher import clean, haversine_m, norm_line, norm_station

log = logging.getLogger("seed_catalog")

AGENCY_MATCH = {"metrobus": r"metrob", "metro": r"colectivo|^metro$|\bstc\b"}   # sobre clean(agency_name)
CLUSTER_M = 250
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday")


# ---------------------------------------------------------------- lectura GTFS
def open_gtfs(source: str) -> zipfile.ZipFile:
    if re.match(r"https?://", source):
        r = requests.get(source, timeout=60)
        r.raise_for_status()
        return zipfile.ZipFile(io.BytesIO(r.content))
    return zipfile.ZipFile(source)


def read(zf: zipfile.ZipFile, name: str, optional: bool = False):
    if name not in zf.namelist():
        if optional:
            return
        raise SystemExit(f"El GTFS no trae {name}.")
    with zf.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline=""))


def minutes(t: str | None) -> int | None:
    m = re.match(r"^\s*(\d+):(\d{2})", t or "")
    return int(m[1]) * 60 + int(m[2]) if m else None   # puede pasar de 1440 (25:10 = 1:10 del día siguiente)


def day_types(row: dict) -> set[str]:
    out = set()
    if any(row.get(d) == "1" for d in WEEKDAYS):
        out.add("weekday")
    if row.get("saturday") == "1":
        out.add("saturday")
    if row.get("sunday") == "1":
        out.add("sunday_holiday")
    return out


def sort_key(line_id: str) -> int:
    t = line_id.split("-", 1)[1]
    return int(t) if t.isdigit() else 10 + ord(t[0]) - ord("A")     # 1..9, A=10, B=11, 12


def pick(counter: Counter | None):
    """Patrón más largo; en empate, el de más viajes."""
    return max(counter, key=lambda p: (len(set(p)), counter[p])) if counter else None


# ---------------------------------------------------------------- estaciones
def group_stops(used: set[str], stops: dict, warn):
    """Agrupa paradas en estaciones físicas → (groups, group_of)."""
    by_parent, loose = defaultdict(list), defaultdict(list)
    for sid in sorted(used):
        s = stops.get(sid)
        if not s:
            warn(f"parada {sid} usada en viajes pero ausente de stops.txt")
            continue
        try:
            lat, lon = float(s["stop_lat"]), float(s["stop_lon"])
        except (KeyError, ValueError):
            warn(f"parada {sid} sin coordenadas válidas")
            continue
        if not (18.5 <= lat <= 20.0 and -100.0 <= lon <= -98.5):
            warn(f"parada {sid} fuera de la CDMX ({lat}, {lon}); se omite")
            continue
        parent = (s.get("parent_station") or "").strip()
        (by_parent[parent] if parent else loose[norm_station(s.get("stop_name"))]).append((sid, s, lat, lon))

    groups, group_of = {}, {}

    def make(key, code, members, parent_stop=None):
        names = Counter((m[1].get("stop_name") or "").strip() for m in members)
        name = (parent_stop or {}).get("stop_name") or names.most_common(1)[0][0]
        groups[key] = {"code": code, "name": name.strip(),
                       "lat": round(sum(m[2] for m in members) / len(members), 6),
                       "lon": round(sum(m[3] for m in members) / len(members), 6),
                       "stop_ids": sorted(m[0] for m in members)}
        for m in members:
            group_of[m[0]] = key

    for parent, members in by_parent.items():
        make(f"p:{parent}", parent, members, stops.get(parent))
    for n, members in loose.items():
        clusters: list[list] = []
        for m in members:
            for c in clusters:
                if haversine_m(c[0][2], c[0][3], m[2], m[3]) <= CLUSTER_M:
                    c.append(m)
                    break
            else:
                clusters.append([m])
        for c in clusters:
            code = min(m[0] for m in c)
            make(f"n:{code}", code, c)
    return groups, group_of


# ---------------------------------------------------------------- intervalos
def build_intervals(zf, trip, stops_of, pattern_of, canon_pat, calendar) -> list[dict]:
    deps = defaultdict(list)                              # (línea, sentido, día) → salidas en 1.ª parada
    obs = defaultdict(lambda: defaultdict(list))          # (línea, día) → hora → [intervalos en s]
    for tid, p in pattern_of.items():
        t = trip[tid]
        if p != canon_pat.get((t["line"], t["dir"])):
            continue
        dep = minutes(stops_of[tid][0][2])
        if dep is not None:
            for day in calendar.get(t["service"], ()):
                deps[(t["line"], t["dir"], day)].append(dep)
    for (lid, _d, day), times in deps.items():
        ts = sorted({x for x in times if x < 1440})
        for a, b in zip(ts, ts[1:]):
            obs[(lid, day)][a // 60].append((b - a) * 60)
    for f in read(zf, "frequencies.txt", optional=True):   # si el feed trae frecuencias explícitas
        t = trip.get(f["trip_id"])
        if not t or pattern_of.get(f["trip_id"]) != canon_pat.get((t["line"], t["dir"])):
            continue
        a, b, hw = minutes(f["start_time"]), minutes(f["end_time"]), int(f["headway_secs"])
        if a is None or b is None or hw <= 0:
            continue
        for day in calendar.get(t["service"], ()):
            for hour in range(a // 60, min((b - 1) // 60, 23) + 1):
                obs[(t["line"], day)][hour].append(hw)

    rows = []
    for (lid, day), by_hour in obs.items():
        spans: list[list[int]] = []
        for h in sorted(by_hour):
            xs, n = sorted(by_hour[h]), len(by_hour[h])
            lo, hi = (xs[int(0.1 * (n - 1))], xs[int(0.9 * (n - 1))]) if n >= 5 else (xs[0], xs[-1])
            lo, hi = max(30, round(lo / 30) * 30), max(30, round(hi / 30) * 30)
            if spans and spans[-1][1] == h * 60 and spans[-1][2:] == [lo, hi]:
                spans[-1][1] = h * 60 + 60                  # fusiona horas contiguas iguales
            else:
                spans.append([h * 60, h * 60 + 60, lo, hi])
        rows += [{"line_id": lid, "day_type": day, "start_min": a, "end_min": b,
                  "min_interval_s": lo, "max_interval_s": hi, "source": "gtfs"} for a, b, lo, hi in spans]
    return rows


# ---------------------------------------------------------------- parseo principal
@dataclass
class Result:
    lines: list = field(default_factory=list)
    stations: dict = field(default_factory=dict)         # code → fila de stations
    line_stations: dict = field(default_factory=dict)    # line_id → [code en orden]
    directions: list = field(default_factory=list)
    intervals: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


def head_for(heads, lid, d, pattern, fallback):
    c = heads.get((lid, d, pattern)) if pattern else None
    return c.most_common(1)[0][0] if c else fallback


def parse(zf, system: str, agency_ids: set[str], route_type: int | None, want_intervals: bool) -> Result:
    res = Result()
    warn = res.warnings.append

    # 1) rutas → líneas
    line_routes, line_color, skipped = defaultdict(list), {}, []
    for r in read(zf, "routes.txt"):
        if r.get("agency_id", "") not in agency_ids:
            continue
        if route_type is not None and r.get("route_type") != str(route_type):
            continue
        lid = norm_line(system, r.get("route_short_name")) or norm_line(system, r.get("route_long_name"))
        if not lid:
            skipped.append(r.get("route_short_name") or r["route_id"])
            continue
        line_routes[lid].append(r["route_id"])
        color = (r.get("route_color") or "").lstrip("#")
        if re.fullmatch(r"[0-9A-Fa-f]{6}", color):
            line_color.setdefault(lid, "#" + color.upper())
    if skipped:
        warn(f"rutas sin número/letra de línea reconocible (omitidas): {sorted(set(skipped))[:10]}")
    route_line = {rid: lid for lid, rids in line_routes.items() for rid in rids}

    # 2) viajes y paradas de cada viaje
    calendar = {r["service_id"]: day_types(r) for r in read(zf, "calendar.txt", optional=True)}
    trip = {}
    for t in read(zf, "trips.txt"):
        lid = route_line.get(t["route_id"])
        if lid:
            trip[t["trip_id"]] = {"line": lid, "route": t["route_id"], "service": t.get("service_id"),
                                  "dir": 1 if t.get("direction_id") == "1" else 0,
                                  "head": (t.get("trip_headsign") or "").strip()}
    stops_of = defaultdict(list)
    for st in read(zf, "stop_times.txt"):
        if st["trip_id"] in trip:
            stops_of[st["trip_id"]].append((int(st["stop_sequence"]), st["stop_id"],
                                            st.get("departure_time") or st.get("arrival_time")))
    pat, heads, route_trips, pattern_of = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter), {}
    for tid, items in list(stops_of.items()):
        items.sort(key=lambda x: x[0])
        if len(items) < 2:
            del stops_of[tid]
            continue
        p, t = tuple(s for _, s, _ in items), trip[tid]
        pattern_of[tid] = p
        pat[(t["line"], t["dir"])][p] += 1
        route_trips[t["line"]][t["route"]] += 1
        if t["head"]:
            heads[(t["line"], t["dir"], p)][t["head"]] += 1

    # 3) estaciones físicas
    stops = {s["stop_id"]: s for s in read(zf, "stops.txt")}
    used = {sid for c in pat.values() for p in c for sid in p}
    groups, group_of = group_stops(used, stops, warn)

    # 4) por línea: orden canónico, sentidos y estaciones
    canon_pat = {k: pick(c) for k, c in pat.items()}
    for lid in sorted(line_routes, key=sort_key):
        p0, p1 = canon_pat.get((lid, 0)), canon_pat.get((lid, 1))
        canon = p0 or (tuple(reversed(p1)) if p1 else None)
        if not canon:
            warn(f"{lid}: sin viajes con paradas; se omite")
            continue
        seq: list[str] = []
        for sid in canon:
            g = group_of.get(sid)
            if g is None:
                continue
            if g in seq:
                if seq[-1] != g:
                    warn(f"{lid}: {groups[g]['name']} aparece dos veces en el recorrido (línea circular); se conserva la primera")
                continue
            seq.append(g)
        if len(seq) < 2:
            warn(f"{lid}: menos de 2 estaciones válidas; se omite")
            continue
        touched = {group_of[s] for (L, _d), c in pat.items() if L == lid for p in c for s in p if s in group_of}
        if touched - set(seq):
            warn(f"{lid}: {len(touched - set(seq))} estación(es) de ramales o servicios alternos no incluidas")

        names = [groups[g]["name"] for g in seq]
        h0 = head_for(heads, lid, 0, p0, names[-1])
        h1 = head_for(heads, lid, 1, p1, names[0])
        res.lines.append({
            "id": lid, "system": system, "short_name": lid.split("-", 1)[1],
            "long_name": f"{names[0]} – {names[-1]}", "color": line_color.get(lid, "#888888"),
            "gtfs_route_id": route_trips[lid].most_common(1)[0][0], "gtfs_route_ids": sorted(line_routes[lid]),
            "sort_order": sort_key(lid), "active": True})
        res.directions += [
            {"line_id": lid, "direction": d, "headsign": h, "headsign_norm": norm_station(h) or clean(h)}
            for d, h in ((0, h0), (1, h1))]
        for g in seq:
            gr = groups[g]
            res.stations[gr["code"]] = {"system": system, "code": gr["code"], "name": gr["name"],
                                        "name_norm": norm_station(gr["name"]), "lat": gr["lat"], "lon": gr["lon"],
                                        "stop_ids": gr["stop_ids"], "active": True}
        res.line_stations[lid] = [groups[g]["code"] for g in seq]

    if want_intervals:
        res.intervals = [r for r in build_intervals(zf, trip, stops_of, pattern_of, canon_pat, calendar)
                         if r["line_id"] in res.line_stations]
        if not res.intervals:
            warn("no se pudieron derivar intervalos (¿faltan calendar.txt, horarios en stop_times o frequencies.txt?)")
    return res


# ---------------------------------------------------------------- escritura
def apply(system: str, res: Result, prune: bool) -> None:
    from db import client, fetch_all, upsert_chunks
    db = client()
    upsert_chunks("lines", res.lines, "id")
    upsert_chunks("stations", list(res.stations.values()), "system,code")
    existing = fetch_all("stations", system=system)
    ids = {s["code"]: s["id"] for s in existing}
    for lid, codes in res.line_stations.items():          # reemplaza el orden de cada línea
        db.table("line_stations").delete().eq("line_id", lid).execute()
        rows = [{"line_id": lid, "station_id": ids[c], "seq": i} for i, c in enumerate(codes, 1)]
        for i in range(0, len(rows), 500):
            db.table("line_stations").insert(rows[i:i + 500]).execute()
    upsert_chunks("line_directions", res.directions, "line_id,direction")
    db.table("stations").delete().eq("system", system).like("code", "demo-%").execute()   # quita el catálogo demo
    stale = [s["code"] for s in existing if s["code"] not in res.stations and not s["code"].startswith("demo-")]
    if stale and prune:
        db.table("stations").delete().eq("system", system).in_("code", stale).execute()
        print(f"  {len(stale)} estaciones anteriores eliminadas (--prune)")
    elif stale:
        print(f"  ⚠ {len(stale)} estaciones previas no vienen en este GTFS; siguen en la base (usa --prune para borrarlas)")
    for lid in {r["line_id"] for r in res.intervals}:
        db.table("service_intervals").delete().eq("line_id", lid).eq("source", "gtfs").execute()
    for i in range(0, len(res.intervals), 500):
        db.table("service_intervals").insert(res.intervals[i:i + 500]).execute()


def summarize(system: str, res: Result) -> None:
    print(f"\n== {system}: {len(res.lines)} líneas, {len(res.stations)} estaciones ==")
    names = {c: s["name"] for c, s in res.stations.items()}
    dirs = {(d["line_id"], d["direction"]): d["headsign"] for d in res.directions}
    for ln in res.lines:
        codes = res.line_stations[ln["id"]]
        print(f"  {ln['id']:<7} {len(codes):>3} estaciones  {names[codes[0]]} → {names[codes[-1]]}"
              f"   sentido 0: «{dirs[(ln['id'], 0)]}», sentido 1: «{dirs[(ln['id'], 1)]}»   {ln['color']}")
    if res.intervals:
        per = Counter((r["line_id"], r["day_type"]) for r in res.intervals)
        print(f"  intervalos: {len(res.intervals)} franjas en {len(per)} combinaciones línea/día")
    for w in res.warnings:
        print(f"  ⚠ {w}")


def list_agencies(zf) -> None:
    routes = defaultdict(list)
    for r in read(zf, "routes.txt"):
        routes[r.get("agency_id", "")].append(r.get("route_type", "?"))
    agencies = list(read(zf, "agency.txt", optional=True)) or [{"agency_id": "", "agency_name": "(sin agency.txt)"}]
    for a in agencies:
        aid = a.get("agency_id", "")
        types = Counter(routes.get(aid, []))
        print(f"agency_id={aid!r:<14} {a.get('agency_name', '')!r:<50} rutas={len(routes.get(aid, []))} route_type={dict(types)}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Carga el catálogo desde un GTFS estático")
    ap.add_argument("--gtfs", default=config.GTFS_URL, help="ruta o URL del .zip (por defecto GTFS_URL)")
    ap.add_argument("--system", choices=["metrobus", "metro"])
    ap.add_argument("--agency-id", action="append", help="agency_id a incluir (repetible); si no, se adivina por nombre")
    ap.add_argument("--route-type", type=int, help="filtra por route_type (Metro suele ser 1)")
    ap.add_argument("--intervals", action="store_true", help="deriva service_intervals del horario programado")
    ap.add_argument("--dry-run", action="store_true", help="no escribe en Supabase")
    ap.add_argument("--prune", action="store_true", help="borra estaciones previas que ya no vienen en el GTFS")
    ap.add_argument("--list-agencies", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    zf = open_gtfs(args.gtfs)
    if args.list_agencies or not args.system:
        return list_agencies(zf)

    agencies = list(read(zf, "agency.txt", optional=True))
    if args.agency_id:
        ids = set(args.agency_id)
    elif not agencies:
        ids = {""}
    else:
        rx = re.compile(AGENCY_MATCH[args.system])
        ids = {a.get("agency_id", "") for a in agencies if rx.search(clean(a.get("agency_name")))}
    if not ids:
        print("No identifiqué la agencia. Revisa --list-agencies y pásala con --agency-id.")
        return list_agencies(zf)
    print(f"Agencias incluidas: {sorted(ids)}")

    res = parse(zf, args.system, ids, args.route_type, args.intervals)
    summarize(args.system, res)
    if not res.lines:
        raise SystemExit("No salió ninguna línea: revisa --agency-id / --route-type con --list-agencies.")
    if args.dry_run:
        print("\n(dry-run: no se escribió nada)")
        return
    apply(args.system, res, args.prune)
    print("\nListo. Recarga la PWA (la primera vez, borra los datos del sitio para limpiar la caché).")


if __name__ == "__main__":
    main()
