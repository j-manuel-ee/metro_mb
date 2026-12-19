"""run_worker.py — Punto de entrada del worker.

  python worker/run_worker.py --once            # un ciclo de todo y termina
  python worker/run_worker.py --once --demo     # avisos de prueba (sample_notices.json)
  python worker/run_worker.py                   # bucle continuo (Metrobús cada 30 s, avisos cada 2 min)
  python worker/run_worker.py --only alerts     # solo avisos (o: --only mb)

Despliegue: bucle en un proceso pequeño (VM/contenedor), o `--once` desde un cron
(GitHub Actions cada 5 min sirve para avisos; para ETA conviene el bucle de 30 s).
"""
import argparse
import logging
import time

import config
import fetch_alerts
import fetch_mb
from db import fetch_all, report_error
from matcher import StationIndex

log = logging.getLogger("worker")


def load_index() -> StationIndex:
    return StationIndex(
        lines=fetch_all("lines", active=True), stations=fetch_all("stations", active=True),
        line_stations=fetch_all("line_stations"), directions=fetch_all("line_directions"))


def main() -> None:
    ap = argparse.ArgumentParser(description="Worker de Metro/Metrobús CDMX")
    ap.add_argument("--once", action="store_true", help="un ciclo y salir")
    ap.add_argument("--demo", action="store_true", help="avisos desde sample_notices.json")
    ap.add_argument("--only", choices=["mb", "alerts"], help="ejecutar solo una tarea")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    ix = load_index()
    if not ix.lines:
        raise SystemExit("El catálogo está vacío: importa líneas/estaciones antes de correr el worker.")
    geoms = fetch_mb.build_geoms(ix)
    log.info("catálogo: %d líneas, %d estaciones", len(ix.lines), len(ix.stations))

    next_mb = next_alerts = 0.0
    next_index = time.monotonic() + config.INDEX_REFRESH_S
    while True:
        now = time.monotonic()
        if now >= next_index:                                    # recarga periódica del catálogo
            ix = load_index()
            geoms = fetch_mb.build_geoms(ix)
            next_index = now + config.INDEX_REFRESH_S
        if args.only != "alerts" and now >= next_mb:
            try:
                fetch_mb.run(ix, geoms)
            except Exception as exc:                             # una fuente caída no tumba el worker
                log.exception("ciclo de Metrobús falló")
                try:
                    report_error("metrobus_vehicles", str(exc))
                except Exception:
                    pass
            next_mb = now + config.MB_POLL_S
        if args.only != "mb" and now >= next_alerts:
            fetch_alerts.run(ix, demo=args.demo)
            next_alerts = now + config.ALERTS_POLL_S
        if args.once:
            return
        time.sleep(1)


if __name__ == "__main__":
    main()
