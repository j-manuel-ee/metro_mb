"""make_test_gtfs.py — Genera un GTFS SINTÉTICO mínimo (.zip) para probar worker/seed_catalog.py
sin descargar nada.  Uso:   python scripts/make_test_gtfs.py [salida.zip]      (por defecto: data/mini_gtfs.zip)

⚠ Son datos de PRUEBA: nombres reales pero coordenadas y horarios inventados. Úsalo con --dry-run, o
solo contra una base de desarrollo. Incluye a propósito casos difíciles: un andén por sentido, un ramal,
una línea con un solo sentido, una parada con coordenadas rotas, un parent_station y frequencies.txt.
"""
import csv
import io
import sys
import zipfile
from pathlib import Path


def table(header, rows):
    b = io.StringIO()
    w = csv.writer(b)
    w.writerow(header)
    w.writerows(rows)
    return b.getvalue()


def hhmm(m):
    return f"{m // 60:02d}:{m % 60:02d}:00"


def build() -> dict[str, str]:
    files = {
        "agency.txt": table(["agency_id", "agency_name"], [
            ["MB", "Metrobús"], ["STC", "Sistema de Transporte Colectivo"], ["TL", "Tren Ligero"]]),
        "routes.txt": table(["route_id", "agency_id", "route_short_name", "route_long_name", "route_type", "route_color"], [
            ["MB1", "MB", "1", "Línea 1 Indios Verdes - El Caminero", 3, "B3261E"],
            ["MB1b", "MB", "1", "Línea 1 Indios Verdes - Perisur", 3, "B3261E"],     # ramal de la misma línea
            ["MB2", "MB", "2", "Línea 2", 3, ""],
            ["M1", "STC", "1", "Línea 1", 1, "F04E98"],
            ["MA", "STC", "A", "Línea A", 1, "981D97"],
            ["TL1", "TL", "TLP", "Tren ligero", 0, ""]]),                              # otra agencia: se ignora
        "calendar.txt": table(["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"],
                              [["WK", 1, 1, 1, 1, 1, 0, 0], ["SA", 0, 0, 0, 0, 0, 1, 0]]),
    }
    stops = [["stop_id", "stop_name", "stop_lat", "stop_lon", "parent_station", "location_type"]]
    for sid, name, lat, lon in [
        ("IV_N", "Indios Verdes", 19.4950, -99.1190), ("IV_S", "Indios Verdes", 19.4952, -99.1192),   # dos andenes
        ("BV_N", "Buenavista", 19.4467, -99.1527), ("BV_S", "Buenavista", 19.4469, -99.1529),
        ("INS_N", "Insurgentes", 19.4236, -99.1627), ("INS_S", "Insurgentes", 19.4238, -99.1629),
        ("CAM_N", "El Caminero", 19.2710, -99.1975), ("CAM_S", "El Caminero", 19.2712, -99.1977),
        ("PER_N", "Perisur", 19.3050, -99.1900),
        ("B2_1", "Tacuba", 19.4590, -99.1880), ("B2_2", "Popotla", 19.4520, -99.1800),
        ("B2_3", "Normal", 19.4470, -99.1700), ("B2_BAD", "Parada rota", 0.0, 0.0)]:
        stops.append([sid, name, lat, lon, "", 0])
    stops += [["P_OBS", "Observatorio", 19.3985, -99.2008, "", 1], ["P_TAC", "Tacubaya", 19.4020, -99.1870, "", 1],
              ["P_PAN", "Pantitlán", 19.4150, -99.0720, "", 1],
              ["OBS_1", "Observatorio", 19.3985, -99.2008, "P_OBS", 0], ["TAC_1", "Tacubaya", 19.4020, -99.1870, "P_TAC", 0],
              ["PAN_A", "Pantitlán", 19.4152, -99.0722, "P_PAN", 0], ["LP_A", "La Paz", 19.3590, -99.0100, "", 0]]
    files["stops.txt"] = table(stops[0], stops[1:])

    trips, stimes = [], []

    def add(prefix, route, direction, headsign, stop_ids, service, start, end, step):
        for i, t0 in enumerate(range(start, end, step)):
            tid = f"{prefix}_{service}_{i}"
            trips.append([tid, route, service, headsign, direction])
            for k, s in enumerate(stop_ids):
                stimes.append([tid, hhmm(t0 + 3 * k), hhmm(t0 + 3 * k), s, k + 1])

    add("a", "MB1", 0, "El Caminero", ["IV_N", "BV_N", "INS_N", "CAM_N"], "WK", 360, 540, 5)      # 6-9 h cada 5 min
    add("a2", "MB1", 0, "El Caminero", ["IV_N", "BV_N", "INS_N", "CAM_N"], "WK", 540, 720, 10)    # 9-12 h cada 10 min
    add("a3", "MB1", 0, "El Caminero", ["IV_N", "BV_N", "INS_N", "CAM_N"], "SA", 420, 600, 15)
    add("b", "MB1", 1, "Indios Verdes", ["CAM_S", "INS_S", "BV_S", "IV_S"], "WK", 360, 540, 5)
    add("c", "MB1b", 0, "Perisur", ["IV_N", "BV_N", "INS_N", "PER_N"], "WK", 360, 400, 20)
    add("d", "MB2", 1, "Tacuba", ["B2_3", "B2_BAD", "B2_2", "B2_1"], "WK", 360, 420, 10)          # solo sentido 1
    add("m", "M1", 0, "Pantitlán", ["OBS_1", "TAC_1"], "WK", 360, 420, 3)
    trips.append(["MA_T0", "MA", "WK", "La Paz", 0])                                              # Línea A por frecuencias
    stimes += [["MA_T0", "05:00:00", "05:00:00", "PAN_A", 1], ["MA_T0", "05:20:00", "05:20:00", "LP_A", 2]]
    files["trips.txt"] = table(["trip_id", "route_id", "service_id", "trip_headsign", "direction_id"], trips)
    files["stop_times.txt"] = table(["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"], stimes)
    files["frequencies.txt"] = table(["trip_id", "start_time", "end_time", "headway_secs"],
                                     [["MA_T0", "05:00:00", "09:00:00", 240], ["MA_T0", "09:00:00", "24:00:00", 360]])
    return files


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "data/mini_gtfs.zip")
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in build().items():
            z.writestr(name, text)
    print(f"GTFS de prueba creado: {out.resolve()}")
