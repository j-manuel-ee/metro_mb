"""db.py — Cliente Supabase (service_role) y utilidades de lectura/escritura."""
from __future__ import annotations

from datetime import datetime, timezone

import config

_client = None


def client():
    """Cliente único con service_role (se salta RLS: úsalo solo en el worker)."""
    global _client
    if _client is None:
        if not config.SUPABASE_URL or not config.SUPABASE_SERVICE_ROLE_KEY:
            raise RuntimeError("Faltan SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY en .env")
        from supabase import create_client  # import perezoso
        _client = create_client(config.SUPABASE_URL, config.SUPABASE_SERVICE_ROLE_KEY)
    return _client


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def fetch_all(table: str, columns: str = "*", page: int = 1000, **eq) -> list[dict]:
    """Lee toda una tabla paginando (PostgREST corta a 1000 filas). eq: filtros de igualdad."""
    rows, start = [], 0
    while True:
        q = client().table(table).select(columns)
        for k, v in eq.items():
            q = q.eq(k, v)
        chunk = q.range(start, start + page - 1).execute().data
        rows += chunk
        if len(chunk) < page:
            return rows
        start += page


def upsert_chunks(table: str, rows: list[dict], on_conflict: str, size: int = 500) -> None:
    for i in range(0, len(rows), size):
        client().table(table).upsert(rows[i:i + size], on_conflict=on_conflict).execute()


def report_ok(source: str, lag_s: int | None = None) -> None:
    client().table("source_health").upsert(
        {"source": source, "last_ok_at": utcnow_iso(), "last_lag_s": lag_s, "last_error": None},
        on_conflict="source").execute()


def report_error(source: str, message: str) -> None:
    # Upsert parcial: no pisa last_ok_at, que sigue diciendo cuándo fue la última lectura buena.
    client().table("source_health").upsert(
        {"source": source, "last_error_at": utcnow_iso(), "last_error": message[:500]},
        on_conflict="source").execute()
