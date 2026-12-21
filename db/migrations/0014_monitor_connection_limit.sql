-- Grafana reads the statistics with the exporter's login too (its dashboards "Queries" and "Storage and indexes"): 2 connections for the
-- exporter, as before, and 2 for Grafana. Changing a login needs a right that the migration login does not have, so an administrator
-- sets the limit first; this file then only records it. Run by an administrator, as on an empty database, it sets it itself.

do $$
begin
  if (select rolconnlimit from pg_roles where rolname = 'shop_monitor') is distinct from 4 then
    alter role shop_monitor connection limit 4;
  end if;
end
$$;
