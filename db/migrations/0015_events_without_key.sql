-- The events lose their primary key. No statement of the app looks an event up by its number, and no other table points to it, but the
-- key was the second largest index (321 MB) and every new event had to be written into it: 1 of 3 pages and a third of the WAL.
-- The number itself stays: the database still gives every event the next one. Only a number that somebody sets by hand could now be
-- there twice.
--
-- To have the key back without stopping the writes:
--   create unique index concurrently events_pkey on shop.events (id);
--   alter table shop.events add constraint events_pkey primary key using index events_pkey;

-- Dropping it takes an instant, but the table has to be free for it. New statements wait behind this one, so it soon gives up
set local lock_timeout = '10s';

alter table shop.events drop constraint events_pkey;
