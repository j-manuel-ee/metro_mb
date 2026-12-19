-- 002_gtfs_ids.sql — Identificadores de origen múltiples (GTFS)
-- Una línea puede tener varias rutas en el feed (ramales, servicios) y una estación
-- física varias paradas (un andén por sentido). Los avisos y las posiciones en vivo
-- llegan con esos ids, así que se guardan todos para poder casarlos.
alter table public.lines    add column if not exists gtfs_route_ids text[] not null default '{}';
alter table public.stations add column if not exists stop_ids       text[] not null default '{}';
create index if not exists stations_stop_ids_idx on public.stations using gin (stop_ids);

comment on column public.lines.gtfs_route_ids is 'Todos los route_id del GTFS que pertenecen a esta línea.';
comment on column public.stations.stop_ids    is 'Todos los stop_id del GTFS agrupados en esta estación física.';
