-- =====================================================================
-- 001_schema.sql · Monitor de Metro y Metrobús CDMX
-- ---------------------------------------------------------------------
-- Modelo de acceso
--   * Lectura pública (anon/authenticated): catálogo, avisos, estado y ETA.
--   * Escritura de catálogo/avisos/ETA: SOLO el worker con la service_role
--     key (se salta RLS, por eso esas tablas no tienen políticas de escritura).
--   * Favoritos y preferencias: cada usuario ve y edita solo lo suyo
--     (auth.uid() = user_id). La PWA usa sesión ANÓNIMA de Supabase Auth.
-- =====================================================================

-- ---------- Tipos ----------------------------------------------------
create type public.transit_system as enum ('metrobus', 'metro');

create type public.alert_kind as enum (
  'normal',          -- sin avisos activos (solo se usa en line_status)
  'notice',          -- aviso informativo
  'delay',           -- retrasos
  'slow_running',    -- marcha lenta / de precaución
  'partial_service', -- servicio parcial o provisional
  'station_closed'   -- estación cerrada
);

create type public.alert_status as enum ('active', 'resolved');

-- ---------- Utilidad: updated_at automático ---------------------------
create function public.set_updated_at() returns trigger
language plpgsql as $$
begin
  new.updated_at = now();
  return new;
end $$;

-- =====================================================================
-- CATÁLOGO (lo carga el worker / un seed; la PWA solo lee)
-- =====================================================================

create table public.lines (
  id            text primary key,                   -- 'MB-1', 'M-1', 'M-A', 'M-12'
  system        public.transit_system not null,
  short_name    text not null,                      -- '1', 'A', '12'
  long_name     text not null,                      -- 'Indios Verdes – El Caminero'
  color         text not null default '#888888'
                check (color ~ '^#[0-9A-Fa-f]{6}$'), -- se usa en CSS: validado
  gtfs_route_id text,                               -- id de ruta en el feed de origen
  sort_order    smallint not null default 0,
  active        boolean not null default true
);
create index lines_system_idx on public.lines (system, sort_order);
create unique index lines_route_uq on public.lines (system, gtfs_route_id)
  where gtfs_route_id is not null;

create table public.stations (
  id        uuid primary key default gen_random_uuid(),
  system    public.transit_system not null,
  code      text not null,                          -- id estable de origen (stop_id / clave)
  name      text not null,
  name_norm text not null,                          -- = worker/matcher.py::norm_station(name)
  lat       double precision not null check (lat between 18.5 and 20.0),
  lon       double precision not null check (lon between -100.0 and -98.5),
  active    boolean not null default true,
  unique (system, code)
);
create index stations_name_idx   on public.stations (system, name_norm);
create index stations_latlon_idx on public.stations (lat, lon);  -- prefiltro por caja

-- Estaciones de cada línea, en orden. seq crece en el sentido 0.
-- (Una estación de correspondencia aparece una vez por línea.)
create table public.line_stations (
  line_id    text not null references public.lines(id)    on delete cascade,
  station_id uuid not null references public.stations(id) on delete cascade,
  seq        smallint not null,
  primary key (line_id, station_id),
  unique (line_id, seq)
);
create index line_stations_station_idx on public.line_stations (station_id);

-- Sentidos de cada línea: 0 = seq crece, 1 = seq decrece.
create table public.line_directions (
  line_id       text not null references public.lines(id) on delete cascade,
  direction     smallint not null check (direction in (0, 1)),
  headsign      text not null,                      -- 'Indios Verdes'
  headsign_norm text not null,                      -- para casar avisos por texto
  primary key (line_id, direction)
);

-- Intervalos entre trenes por franja (Metro). NO es telemetría: es una
-- estimación por horario. ⚠ Carga aquí cifras oficiales; la PWA trae valores
-- de ejemplo en config.js solo como respaldo.
create table public.service_intervals (
  id              bigint generated always as identity primary key,
  line_id         text not null references public.lines(id) on delete cascade,
  day_type        text not null check (day_type in ('weekday', 'saturday', 'sunday_holiday')),
  start_min       smallint not null check (start_min between 0 and 1439),  -- minutos desde 00:00
  end_min         smallint not null check (end_min between 1 and 1440),
  min_interval_s  int not null check (min_interval_s > 0),
  max_interval_s  int not null,
  source          text not null default 'manual',
  check (end_min > start_min),
  check (max_interval_s >= min_interval_s)
);
create index service_intervals_idx on public.service_intervals (line_id, day_type, start_min);

-- =====================================================================
-- ESTADO EN VIVO (lo escribe el worker)
-- =====================================================================

-- Avisos. La ANTI-DUPLICACIÓN vive aquí:
--   fingerprint = hash(sistema|línea|estación|sentido|tipo)  → identidad del aviso
--   content_hash = hash del texto normalizado                → ¿cambió el texto?
--   version     = solo sube cuando hay un cambio que amerita avisar de nuevo
--                 (aviso nuevo o escalada de severidad). El cliente notifica
--                 una vez por (id, version).
create table public.station_alerts (
  id            bigint generated always as identity primary key,
  system        public.transit_system not null,
  line_id       text references public.lines(id) on delete cascade,        -- null = todo el sistema
  station_id    uuid references public.stations(id) on delete set null,    -- null = toda la línea
  direction     smallint check (direction in (0, 1)),                      -- null = ambos sentidos
  kind          public.alert_kind not null check (kind <> 'normal'),
  severity      smallint not null default 1 check (severity between 1 and 3),
  title         text not null,
  body          text,
  source        text not null,
  source_url    text,
  fingerprint   text not null,
  content_hash  text not null,
  status        public.alert_status not null default 'active',
  version       int not null default 1,
  miss_count    smallint not null default 0,   -- ciclos seguidos sin verse en la fuente
  first_seen_at timestamptz not null default now(),
  last_seen_at  timestamptz not null default now(),
  resolved_at   timestamptz,
  updated_at    timestamptz not null default now()
);
-- Un solo aviso ACTIVO por huella: la base impide duplicados aunque falle el worker.
create unique index station_alerts_active_fp_uq on public.station_alerts (fingerprint)
  where status = 'active';
create index station_alerts_active_idx  on public.station_alerts (system, line_id) where status = 'active';
create index station_alerts_station_idx on public.station_alerts (station_id) where station_id is not null;
create trigger station_alerts_updated before update on public.station_alerts
  for each row execute function public.set_updated_at();

-- Último estado conocido por línea (caché para comparar y para la PWA).
-- 'normal' significa "sin avisos activos en las fuentes conectadas", no un
-- "servicio normal" oficial.
create table public.line_status (
  line_id     text primary key references public.lines(id) on delete cascade,
  status      public.alert_kind not null default 'normal',
  detail      text,
  state_hash  text not null,
  changed_at  timestamptz not null default now()
);

-- Caché de ETA del Metrobús: una fila por (estación, línea, sentido), se
-- sobrescribe en cada ciclo (no crece). arrivals = [{vehicle_id, eta_s,
-- dist_m, data_age_s}], con eta_s medido en fetched_at y data_age_s = edad del
-- dato de la unidad en ese momento → la PWA muestra el desfase real.
create table public.eta_snapshots (
  station_id    uuid not null references public.stations(id) on delete cascade,
  line_id       text not null references public.lines(id) on delete cascade,
  direction     smallint not null check (direction in (0, 1)),
  arrivals      jsonb not null default '[]'::jsonb,
  vehicles_seen int not null default 0,
  source_ts     timestamptz,                     -- dato más reciente de la fuente
  fetched_at    timestamptz not null default now(),
  primary key (station_id, line_id, direction)
);
create index eta_snapshots_line_idx on public.eta_snapshots (line_id, direction);

-- Posición previa de cada unidad (para inferir sentido si la fuente no lo trae).
-- Interna: sin políticas → invisible para la PWA.
create table public.vehicle_state (
  vehicle_id  text primary key,
  line_id     text not null references public.lines(id) on delete cascade,
  s_m         real not null,                     -- metros desde la estación 1 de la línea
  direction   smallint check (direction in (0, 1)),
  observed_at timestamptz not null
);

-- Salud de cada fuente (¿cuándo respondió por última vez y con qué edad?).
create table public.source_health (
  source        text primary key,
  last_ok_at    timestamptz,
  last_error_at timestamptz,
  last_error    text,
  last_lag_s    int
);

-- =====================================================================
-- USUARIO (sesión anónima de Supabase Auth)
-- =====================================================================

create table public.user_preferences (
  user_id           uuid primary key default auth.uid() references auth.users(id) on delete cascade,
  default_system    public.transit_system not null default 'metrobus',
  notify_enabled    boolean not null default false,
  notify_kinds      public.alert_kind[] not null
                    default array['station_closed','partial_service','slow_running']::public.alert_kind[],
  push_subscription jsonb,                       -- reservado para Web Push (VAPID)
  updated_at        timestamptz not null default now()
);
create trigger user_preferences_updated before update on public.user_preferences
  for each row execute function public.set_updated_at();

create table public.favorites (
  id         uuid primary key default gen_random_uuid(),
  user_id    uuid not null default auth.uid() references auth.users(id) on delete cascade,
  system     public.transit_system not null,
  line_id    text not null references public.lines(id) on delete cascade,
  station_id uuid not null references public.stations(id) on delete cascade,
  direction  smallint check (direction in (0, 1)),   -- null = ambos
  label      text,
  created_at timestamptz not null default now()
);
create unique index favorites_uq on public.favorites
  (user_id, line_id, station_id, coalesce(direction, -1));
create index favorites_user_idx on public.favorites (user_id);

-- =====================================================================
-- RLS + permisos
-- =====================================================================
do $$
declare t text;
begin
  -- Tablas públicas de solo lectura
  foreach t in array array['lines','stations','line_stations','line_directions',
                           'service_intervals','station_alerts','line_status',
                           'eta_snapshots','source_health'] loop
    execute format('alter table public.%I enable row level security', t);
    execute format('revoke all on public.%I from anon, authenticated', t);
    execute format('grant select on public.%I to anon, authenticated', t);
    execute format('create policy "lectura publica" on public.%I for select
                    to anon, authenticated using (true)', t);
  end loop;
end $$;

-- Interna: RLS activa, sin políticas y sin permisos (solo service_role).
alter table public.vehicle_state enable row level security;
revoke all on public.vehicle_state from anon, authenticated;

-- Datos del usuario: solo los propios.
alter table public.favorites        enable row level security;
alter table public.user_preferences enable row level security;
revoke all on public.favorites, public.user_preferences from anon, authenticated;
grant select, insert, update, delete on public.favorites, public.user_preferences to authenticated;

create policy "favoritos propios" on public.favorites
  for all to authenticated
  using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);

create policy "preferencias propias" on public.user_preferences
  for all to authenticated
  using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);

grant all on all tables in schema public to service_role;

-- Realtime: la PWA recibe avisos y cambios de estado sin sondear.
alter publication supabase_realtime add table public.station_alerts, public.line_status;

-- ---------------------------------------------------------------------
-- Ejemplo mínimo para probar (descomenta y ajusta; el catálogo real se
-- importa con un seed desde el GTFS estático):
-- insert into public.lines (id, system, short_name, long_name, color, gtfs_route_id)
--   values ('MB-1','metrobus','1','Indios Verdes – El Caminero','#B3261E','1');
-- ---------------------------------------------------------------------
