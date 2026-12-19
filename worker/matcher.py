"""matcher.py — Normalización y casado de líneas, estaciones y sentidos.

Las fuentes nombran lo mismo de formas distintas ("Estación Hospital General",
"HOSPITAL GENERAL", "Línea 3", "L3"). Todo pasa por aquí para producir los IDs
canónicos de la base. REGLA: si no se puede casar con certeza, se devuelve None
(mejor un aviso más general que uno atribuido a la estación equivocada).
"""
from __future__ import annotations

import difflib
import hashlib
import math
import re
import unicodedata


def clean(s: str | None) -> str:
    """minúsculas, sin acentos ni signos, espacios colapsados."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s)).strip()


# Variantes → nombre canónico (ya normalizado). Ejemplos: amplía con tus casos reales
# (cada "estación sin casar" que aparezca en el log es un alias pendiente).
STATION_ALIASES = {
    "cu": "ciudad universitaria",
}
_STATION_NOISE = re.compile(r"\b(estacion|metrobus|metro|terminal)\b")
_DIR_NOISE = re.compile(r"\b(con destino a|sentido|direccion|dir|hacia|destino)\b")
_LINE_RE = re.compile(r"\b(?:linea|line|l)\s*0*([0-9]{1,2}|[ab])\b")


def norm_station(raw: str | None) -> str:
    n = re.sub(r"\s+", " ", _STATION_NOISE.sub(" ", clean(raw))).strip()
    return STATION_ALIASES.get(n, n)


def norm_direction_text(raw: str | None) -> str:
    return re.sub(r"\s+", " ", _DIR_NOISE.sub(" ", clean(raw))).strip()


def norm_line(system: str, raw: str | None) -> str | None:
    """'Línea 3' / 'L3' / '3' → 'MB-3' o 'M-3' (Metro: 1-9, A, B, 12)."""
    n = clean(raw)
    m = _LINE_RE.search(n) or re.fullmatch(r"0*([0-9]{1,2}|[ab])", n)
    return f"{'MB' if system == 'metrobus' else 'M'}-{m.group(1).upper()}" if m else None


def fingerprint(system, line_id, station_id, direction, kind) -> str:
    """Identidad estable de un aviso: mismo alcance + mismo tipo = mismo aviso."""
    key = "|".join(str(x) if x is not None else "*" for x in (system, line_id, station_id, direction, kind))
    return hashlib.sha1(key.encode()).hexdigest()


def content_hash(*texts: str) -> str:
    return hashlib.sha1(clean(" ".join(t or "" for t in texts)).encode()).hexdigest()


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * 6_371_008.8 * math.asin(min(1.0, math.sqrt(a)))


class StationIndex:
    """Índices en memoria del catálogo (se arma desde las tablas de Supabase)."""

    def __init__(self, lines, stations, line_stations, directions):
        self.lines = {l["id"]: l for l in lines}
        self.route_to_line = {}
        for l in lines:   # una línea puede tener varias rutas en el feed (ramales)
            for rid in {l.get("gtfs_route_id"), *(l.get("gtfs_route_ids") or [])} - {None, ""}:
                self.route_to_line[(l["system"], str(rid))] = l["id"]
        self.stations = {s["id"]: s for s in stations}
        self.by_code = {}
        for s in stations:   # una estación puede agrupar varias paradas (un andén por sentido)
            for code in {s["code"], *(s.get("stop_ids") or [])}:
                self.by_code[(s["system"], str(code))] = s
        self.by_name: dict[tuple[str, str], list[dict]] = {}
        for s in stations:  # name_norm lo calculó el seed con norm_station()
            self.by_name.setdefault((s["system"], s["name_norm"]), []).append(s)
        self.names: dict[str, list[str]] = {}
        for system, n in self.by_name:
            self.names.setdefault(system, []).append(n)
        self.line_stations: dict[str, list[dict]] = {}   # línea → estaciones por seq
        self.lines_of: dict[str, set[str]] = {}          # estación → líneas
        for ls in sorted(line_stations, key=lambda r: r["seq"]):
            st = self.stations.get(ls["station_id"])
            if st:
                self.line_stations.setdefault(ls["line_id"], []).append(st)
                self.lines_of.setdefault(st["id"], set()).add(ls["line_id"])
        self.heads: dict[str, dict[int, str]] = {}
        for d in directions:
            self.heads.setdefault(d["line_id"], {})[d["direction"]] = d["headsign_norm"]

    def line_for_route(self, system: str, route_id) -> str | None:
        return self.route_to_line.get((system, str(route_id))) if route_id not in (None, "") else None

    def station_by_code(self, system: str, code) -> dict | None:
        return self.by_code.get((system, str(code)))

    def station(self, system: str, raw: str, line_id: str | None = None, cutoff: float = 0.86) -> dict | None:
        n = norm_station(raw)
        if not n:
            return None
        cands = self.by_name.get((system, n), [])
        if not cands:                                    # aproximado, solo si es muy parecido
            close = difflib.get_close_matches(n, self.names.get(system, []), n=1, cutoff=cutoff)
            cands = self.by_name[(system, close[0])] if close else []
        if line_id and len(cands) > 1:                   # desambigua con la línea del aviso
            cands = [s for s in cands if line_id in self.lines_of.get(s["id"], ())] or cands
        return cands[0] if len(cands) == 1 else None     # ambiguo → no adivinar

    def direction(self, line_id: str, raw: str) -> int | None:
        """'hacia El Caminero' → 0/1 según line_directions. None = ambos/desconocido."""
        n = norm_direction_text(raw)
        heads = self.heads.get(line_id, {})
        if not n or "ambos" in n.split():
            return None
        for d, h in heads.items():
            if h and (h in n or n in h):
                return d
        close = difflib.get_close_matches(n, list(heads.values()), n=1, cutoff=0.8)
        return next((d for d, h in heads.items() if close and h == close[0]), None)