-- The login of the database exporter on the monitoring server. Statistics only, through obs_monitor (pg_monitor): it
-- sees every session and statement, but no table data. It has no password here: db/set_app_password.py sets one.
-- The exporter keeps one connection and opens a second one for every scrape, hence the limit of 2.
-- Run by the administrator: creating a login needs a right the migration login does not have.

do $$
begin
  if not exists (select from pg_roles where rolname = 'shop_monitor') then
    create role shop_monitor login connection limit 2;
  end if;
end
$$;

grant obs_monitor to shop_monitor;

-- A monitoring query never holds a connection, or the database, for long
alter role shop_monitor set statement_timeout = '5s';
