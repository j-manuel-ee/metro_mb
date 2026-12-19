"""fetch_alerts.py — Avisos (cierres, servicio parcial, marcha lenta…) sin duplicados.

Tres pasos separados a propósito:
  1) FUENTES  → lista de `Notice` crudos (aquí se conectan los endpoints).
  2) NORMALIZAR → `Observed`: línea/estación/sentido/tipo canónicos + huella.
  3) SINCRONIZAR → compara contra los avisos activos en la BD y escribe SOLO cambios reales.
Si una fuente falla, NO se sincroniza (un fallo de red no debe "resolver" avisos).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import requests

import config
from db import client, fetch_all, report_error, report_ok, upsert_chunks, utcnow_iso
from matcher import StationIndex, clean, content_hash, fingerprint, norm_line

log = logging.getLogger("fetch_alerts")

KIND_RANK = {"normal": 0, "notice": 1, "delay": 2, "slow_running": 3, "partial_service": 4, "station_closed": 5}
DEFAULT_SEVERITY = {"notice": 1, "delay": 2, "slow_running": 2, "partial_service": 3, "station_closed": 3}


@dataclass
class Notice:
    """Aviso crudo tal como lo entrega una fuente (todo opcional salvo system)."""
    system: str
    title: str = ""
    text: str = ""
    route_id: str | None = None        # id de ruta de la fuente (→ lines.gtfs_route_id)
    line_raw: str | None = None        # "Línea 3"
    station_code: str | None = None    # stop_id de la fuente (→ stations.code)
    station_raw: str | None = None     # "Hospital General"
    direction: int | None = None       # ya en 0/1 si la fuente lo da
    direction_raw: str | None = None   # "hacia Tenayuca"
    kind_hint: str | None = None
    severity: int | None = None        # 1 info · 2 precaución · 3 grave, si la fuente lo da


@dataclass
class Observed:
    """Aviso normalizado, listo para comparar contra la BD."""
    system: str
    line_id: str | None
    station_id: str | None
    direction: int | None
    kind: str
    severity: int
    title: str
    body: str | None
    source: str
    fingerprint: str
    content_hash: str


# =====================================================================
# 1) FUENTES — PUNTOS DE CONEXIÓN #2 y #3
# =====================================================================
def fetch_mb_alerts() -> list[Notice] | None:
    """PUNTO #2 — avisos del Metrobús. MB_ALERTS_FORMAT: 'gtfsrt' (Alerts) o 'json'.
    Devuelve None si no está configurada (se omite sin error)."""
    if not config.MB_ALERTS_URL:
        return None
    r = requests.get(config.MB_ALERTS_URL, headers=config.MB_API_HEADERS, timeout=config.HTTP_TIMEOUT_S)
    r.raise_for_status()
    if config.MB_ALERTS_FORMAT == "gtfsrt":
        return _parse_gtfsrt_alerts(r.content)
    return _notices_from_json(r.json(), "metrobus")


def fetch_metro_notices() -> list[Notice] | None:
    """PUNTO #3 — avisos del STC Metro. No verifiqué un feed oficial estructurado de avisos:
    conecta aquí la fuente que elijas (tu propio extractor, un JSON intermedio, etc.) y
    publícala en METRO_NOTICES_URL con el formato descrito en _notices_from_json().
    Respeta los términos de uso de la fuente que uses."""
    if not config.METRO_NOTICES_URL:
        return None
    r = requests.get(config.METRO_NOTICES_URL, timeout=config.HTTP_TIMEOUT_S)
    r.raise_for_status()
    return _notices_from_json(r.json(), "metro")


def _notices_from_json(payload, default_system: str) -> list[Notice]:
    """Formato genérico: [{"system","line","route_id","station","stop_id","direction","title","text","kind"}]."""
    items = payload if isinstance(payload, list) else payload.get("notices", [])
    out = []
    for it in items:
        kind = it.get("kind")
        out.append(Notice(
            system=it.get("system", default_system), title=it.get("title") or "", text=it.get("text") or "",
            route_id=it.get("route_id"), line_raw=it.get("line"), station_code=it.get("stop_id"),
            station_raw=it.get("station"), direction_raw=it.get("direction"),
            kind_hint=kind if kind in KIND_RANK else None, severity=it.get("severity")))
    return out


_EFFECT_KIND = {"NO_SERVICE": "station_closed", "REDUCED_SERVICE": "partial_service",
                "MODIFIED_SERVICE": "partial_service", "DETOUR": "partial_service",
                "SIGNIFICANT_DELAYS": "delay"}


def _parse_gtfsrt_alerts(raw: bytes) -> list[Notice]:
    from google.transit import gtfs_realtime_pb2  # pip install gtfs-realtime-bindings
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(raw)

    def tr(ts) -> str:  # TranslatedString → texto en español si existe
        for t in ts.translation:
            if t.language.lower().startswith("es"):
                return t.text
        return ts.translation[0].text if ts.translation else ""

    out = []
    for e in feed.entity:
        if not e.HasField("alert"):
            continue
        a = e.alert
        effect = gtfs_realtime_pb2.Alert.Effect.Name(a.effect)
        for ie in (list(a.informed_entity) or [None]):
            stop = ie.stop_id if ie is not None and ie.stop_id else None
            kind = _EFFECT_KIND.get(effect)
            if effect == "NO_SERVICE" and not stop:
                kind = "partial_service"      # sin servicio en la línea ≠ estación cerrada
            sev = {2: 1, 3: 2, 4: 3}.get(getattr(a, "severity_level", 0))
            direction = None   # ie.trip.direction_id → pásalo por config.MB_DIRECTION_MAP si lo usas
            out.append(Notice(
                system="metrobus", title=tr(a.header_text), text=tr(a.description_text),
                route_id=ie.route_id if ie is not None and ie.route_id else None,
                station_code=stop, direction=direction, kind_hint=kind, severity=sev))
    return out


def _demo_notices(system: str) -> list[Notice]:
    """Modo --demo: avisos de prueba (worker/sample_notices.json) para probar el flujo completo."""
    data = json.loads((Path(__file__).parent / "sample_notices.json").read_text(encoding="utf-8"))
    return _notices_from_json([d for d in data if d["system"] == system], system)


# =====================================================================
# 2) NORMALIZAR
# =====================================================================
_RULES = [  # el orden importa: un "restablecido" gana sobre la palabra "cerrada" del mismo texto
    ("normal", r"\b(servicio normal|restablec\w+|reanud\w+|reabr\w+|reabierta)\b"),
    ("station_closed", r"\b(cerrad[ao]s?|cierre|sin servicio en (la )?estacion|no (da|dan|brinda|brindan) servicio)\b"),
    ("partial_service", r"\b(servicio parcial|servicio provisional|servicio limitado|sin servicio entre|solo (da|opera|hay) servicio)\b"),
    ("slow_running", r"\b(marcha lenta|marcha de precaucion|velocidad reducida)\b"),
    ("delay", r"\b(retrasos?|demoras?|lentitud)\b"),
]


def classify(text: str) -> str:
    n = clean(text)
    return next((k for k, rx in _RULES if re.search(rx, n)), "notice")


def to_observed(n: Notice, ix: StationIndex, source: str) -> Observed | None:
    system = n.system
    line_id = ix.line_for_route(system, n.route_id)
    if not line_id and n.line_raw:
        line_id = norm_line(system, n.line_raw)
    if line_id and line_id not in ix.lines:
        log.warning("línea desconocida %r en aviso %r: se trata como aviso general", line_id, n.title)
        line_id = None

    station = ix.station_by_code(system, n.station_code) if n.station_code else (
        ix.station(system, n.station_raw, line_id) if n.station_raw else None)
    if station and not line_id:                       # estación de una sola línea → deduce la línea
        served = ix.lines_of.get(station["id"], set())
        line_id = next(iter(served)) if len(served) == 1 else None

    direction = n.direction
    if direction is None and line_id and n.direction_raw:
        direction = ix.direction(line_id, n.direction_raw)   # None = ambos sentidos

    text = f"{n.title} {n.text}".strip()
    if not text:
        return None
    kind = n.kind_hint or classify(text)
    if (n.station_code or n.station_raw) and station is None and kind != "normal":
        log.warning("estación sin casar: %r (línea %s) → agrega un alias en matcher.STATION_ALIASES",
                    n.station_raw or n.station_code, line_id)
        kind = "notice"      # no afirmes un cierre que no puedes ubicar en una estación

    sid = station["id"] if station else None
    return Observed(
        system=system, line_id=line_id, station_id=sid, direction=direction, kind=kind,
        severity=min(3, max(1, n.severity or DEFAULT_SEVERITY.get(kind, 1))),
        title=(n.title or n.text)[:140], body=(n.text or None) if n.title else None, source=source,
        fingerprint=fingerprint(system, line_id, sid, direction, kind),
        content_hash=content_hash(n.title, n.text))


# =====================================================================
# 3) SINCRONIZAR — solo cambios reales
# =====================================================================
def sync(system: str, observed: list[Observed]) -> dict:
    """Compara lo observado con los avisos activos y escribe únicamente diferencias.

    · aviso nuevo (huella no activa)        → INSERT, version 1        (el cliente notifica)
    · mismo aviso, la fuente sube severidad → version+1                (notifica de nuevo)
    · cambia el TIPO (p. ej. marcha lenta → servicio parcial) = otra huella = aviso nuevo
    · mismo aviso, solo cambió el texto     → se actualiza en silencio (no notifica)
    · mismo aviso sin cambios               → no se toca la BD (salvo latido cada ALERT_HEARTBEAT_S)
    · desaparece N ciclos seguidos / "normal" explícito → resuelto
    """
    db, now = client(), utcnow_iso()
    active = {r["fingerprint"]: r for r in fetch_all("station_alerts", system=system, status="active")}

    current: dict[str, Observed] = {}                  # deduplica dentro del propio ciclo
    for o in observed:
        if o.kind != "normal" and (o.fingerprint not in current or o.severity > current[o.fingerprint].severity):
            current[o.fingerprint] = o
    explicit_ok = {(o.line_id, o.station_id, o.direction) for o in observed if o.kind == "normal"}
    stats = {"new": 0, "escalated": 0, "updated": 0, "resolved": 0}

    for fp, o in current.items():
        row = active.get(fp)
        if row is None:
            try:
                db.table("station_alerts").insert({
                    "system": o.system, "line_id": o.line_id, "station_id": o.station_id, "direction": o.direction,
                    "kind": o.kind, "severity": o.severity, "title": o.title, "body": o.body, "source": o.source,
                    "fingerprint": fp, "content_hash": o.content_hash}).execute()
                stats["new"] += 1
            except Exception as exc:                   # otro worker la insertó a la vez: el índice único protege
                if "23505" not in str(exc):
                    raise
            continue
        patch: dict = {}
        if row["miss_count"]:
            patch["miss_count"] = 0
        if row["content_hash"] != o.content_hash:
            patch |= {"title": o.title, "body": o.body, "content_hash": o.content_hash}
        if o.severity != row["severity"]:
            patch["severity"] = o.severity
            if o.severity > row["severity"]:
                patch["version"] = row["version"] + 1
                stats["escalated"] += 1
        quiet_s = (datetime.now(timezone.utc) - datetime.fromisoformat(row["last_seen_at"])).total_seconds()
        if patch or quiet_s > config.ALERT_HEARTBEAT_S:
            db.table("station_alerts").update({**patch, "last_seen_at": now}).eq("id", row["id"]).execute()
            stats["updated"] += 1

    for fp, row in active.items():
        if fp in current:
            continue
        scope = (row["line_id"], row["station_id"], row["direction"])
        if scope in explicit_ok or row["miss_count"] + 1 >= config.ALERT_MISS_LIMIT:
            db.table("station_alerts").update(
                {"status": "resolved", "resolved_at": now, "version": row["version"] + 1}).eq("id", row["id"]).execute()
            stats["resolved"] += 1
        else:
            db.table("station_alerts").update({"miss_count": row["miss_count"] + 1}).eq("id", row["id"]).execute()
    return stats


def refresh_line_status(system: str, ix: StationIndex) -> None:
    """Estado por línea = el aviso activo más grave. Solo se escribe si cambió (hash)."""
    worst: dict[str, dict] = {}
    for a in fetch_all("station_alerts", system=system, status="active"):
        lid = a["line_id"]
        if lid and (lid not in worst or KIND_RANK[a["kind"]] > KIND_RANK[worst[lid]["kind"]]):
            worst[lid] = a
    known = {r["line_id"]: r for r in fetch_all("line_status")}
    now, rows = utcnow_iso(), []
    for lid, line in ix.lines.items():
        if line["system"] != system:
            continue
        a = worst.get(lid)
        status, detail = (a["kind"], a["title"]) if a else ("normal", None)
        h = hashlib.sha1(f"{status}|{detail}".encode()).hexdigest()
        if lid not in known or known[lid]["state_hash"] != h:
            rows.append({"line_id": lid, "status": status, "detail": detail, "state_hash": h, "changed_at": now})
    upsert_chunks("line_status", rows, "line_id")


SOURCES = {  # sistema → (nombre de fuente en source_health, función)
    "metrobus": ("metrobus_alerts", fetch_mb_alerts),
    "metro": ("metro_notices", fetch_metro_notices),
}


def run(ix: StationIndex, demo: bool = False) -> dict:
    results = {}
    for system, (source, fetcher) in SOURCES.items():
        try:
            notices = _demo_notices(system) if demo else fetcher()
            if notices is None:
                log.info("%s: fuente no configurada, se omite", system)
                continue
            observed = [o for n in notices if (o := to_observed(n, ix, source))]
            results[system] = sync(system, observed)
            refresh_line_status(system, ix)
            report_ok(source)
            log.info("avisos %s: %s", system, results[system])
        except Exception as exc:       # fuente caída ≠ avisos resueltos: no se sincroniza
            log.exception("avisos %s: falló la fuente, no se modifica nada", system)
            report_error(source, str(exc))
    return results
