# Database schema

An online shop: customers place orders for products, pay and write reviews; the clickstream records what they do. The tables are related
enough for realistic joins, and the data is uneven enough that the same query can need a different plan for a different value.

Code: [`db/migrations`](../db/migrations), [`db/seed`](../db/seed). Instance and settings: [ADR-0005](adr/0005-database.md).

## Diagram

```mermaid
erDiagram
    categories  |o--o{ categories  : "parent of"
    categories  ||--o{ products    : contains
    products    ||--o| inventory   : "stock of"
    customers   ||--o{ orders      : places
    orders      ||--o{ order_items : "consists of"
    products    ||--o{ order_items : "sold in"
    orders      ||--o{ payments    : "paid by"
    products    ||--o{ reviews     : "rated in"
    customers   ||--o{ reviews     : writes
    customers   |o..o{ events      : "no foreign key"
    products    |o..o{ events      : "no foreign key"

    categories {
        integer id PK
        integer parent_id FK "null for main categories"
        text name
    }
    customers {
        bigint id PK
        text email
        text full_name
        char country
        boolean is_business
        timestamptz created_at
        timestamptz last_login_at "nullable"
    }
    products {
        bigint id PK
        integer category_id FK
        text sku
        text name
        text description
        numeric price
        jsonb attributes "color, size, weight"
        boolean is_active
        timestamptz created_at
    }
    inventory {
        bigint product_id PK, FK
        integer quantity
        timestamptz updated_at
    }
    orders {
        bigint id PK
        bigint customer_id FK
        text status
        numeric total
        timestamptz created_at
        timestamptz updated_at
    }
    order_items {
        bigint order_id PK, FK
        smallint line_no PK
        bigint product_id FK
        integer quantity
        numeric unit_price
    }
    payments {
        bigint id PK
        bigint order_id FK
        text method
        text status
        numeric amount
        timestamptz created_at
    }
    reviews {
        bigint id PK
        bigint product_id FK
        bigint customer_id FK
        smallint rating
        text title
        text body
        timestamptz created_at
    }
    events {
        bigint id "no key"
        bigint customer_id "null for anonymous visitors"
        bigint product_id "nullable"
        text event_type
        uuid session_id
        jsonb payload
        timestamptz created_at
    }
```

## Design decisions

| Decision | Reason | Alternative not chosen |
|---|---|---|
| The tables started with their primary keys as the only indexes | Every further index is added with a measurement before and after (below) | Indexing up front: the starting point could not be measured |
| `events` is one table without foreign keys and without a primary key (below) | Inserts stay cheap, and a large time-ordered table suits the BRIN and B-tree comparison | Partitioning by month: it hides the effect of the index itself |
| `unit_price` is copied into `order_items` | A later price change must not change old orders | Reading the product's current price |
| `orders.total` is stored | Avoids summing the lines on every read | Computing it each time (a stored total can drift from its lines) |
| Status columns are `text` with a check | Allowed values are visible in the table and easy to extend | Enum types: harder to change |
| Keys are identity columns | Standard SQL; new rows are appended to the index in order | Random UUIDs: larger, and they spread writes over the whole index |
| Migrations are numbered SQL files run by [`migrate.sh`](../db/migrate.sh) | The SQL stays visible; only `psql` is needed | Flyway, Alembic: another tool for the same files |

## Indexes beyond the primary keys

| Index | Made for | Pages read, before and after | Size |
|---|---|---|---|
| `orders_customer_id_created_at_idx` on `orders (customer_id, created_at)` ([0008](../db/migrations/0008_order_history_index.sql)) | The order history of one customer, newest first | 51,810 (the whole table) → 14 to 47 | 151 MB |
| `payments_order_id_idx` on `payments (order_id)` ([0009](../db/migrations/0009_payments_order_index.sql)) | The payments of one order: shown with the order, changed with its status | 47,837 (the whole table) → 4 | 107 MB |
| `orders_status_created_at_id_idx` on `orders (status, created_at, id) where status <> 'delivered'` ([0010](../db/migrations/0010_orders_by_status_index.sql)) | The oldest orders of a status: open, cancelled or returned ones | 51,796 (the whole table) → 6 to 20 | 5 MB |
| `events_created_at_idx`, BRIN on `events (created_at)`, 128 pages per range, `autosummarize` ([0011](../db/migrations/0011_events_created_at_index.sql)) | The event counts of a time window, a week for the report | 188,507 (the whole table) → 2,640 | 72 kB |
| `orders_created_at_idx`, BRIN on `orders (created_at)`, 128 pages per range, `autosummarize` ([0012](../db/migrations/0012_orders_created_at_index.sql)) | The top products of a period, together with a statement that reads only the period's order lines | 180,397 (all orders and all order lines) → 28,904 on average, half of the calls for a quarter | 32 kB |
| `reviews_product_id_created_at_idx` on `reviews (product_id, created_at)` ([0017](../db/migrations/0017_product_reviews_index.sql)) | The 10 newest reviews of a product, shown with the product | 18,536 (the whole table) → 11.5 | 30 MB |
| `customers_lower_email_idx`, unique, on `customers (lower(email))` ([0018](../db/migrations/0018_customer_email_index.sql)) | A customer by email address, however it is written; no second account with the same address | 5,637 (the whole table) → 3.7 | 19 MB |

**Order history:** under load a call reads 14.5 pages on average. Why this index, and the three others that were tried:
[INV-01](investigations/01-order-history.md).

**Payments of an order:** under load, showing an order reads 4 pages. Why not a hash index or a BRIN index with only 72 kB:
[INV-02](investigations/02-order-payments.md).

**Orders by status:** a partial index. The delivered orders, 98 of 100, are left out: a list of them still reads the whole table. With them the
index would take about 220 MB. The application never prepares this statement, so that PostgreSQL always knows which status is asked for:
[INV-03](investigations/03-orders-by-status.md). Every order that moves on leaves a dead entry at the start of this index. Autovacuum removes them
after 2,000 dead rows ([0016](../db/migrations/0016_orders_autovacuum.sql)); by the server's setting it would never come:
[INV-07](investigations/07-cleanup.md).

**Events by time:** a BRIN index keeps only the lowest and highest time of each 128 pages. It fits because events are written in time order
and never changed. A B-tree would take 323 MB and read more pages from a week up. `autosummarize` lets autovacuum summarize each new range as
soon as the next one starts; without it, every query would also read all rows added since the build. Under load a week reads 2,640 pages:
[INV-04](investigations/04-event-counts.md).

**Orders by time:** the index alone doesn't help the report of top products, because the order lines have no time and were still read in
full. The statement therefore asks for the lowest and highest order number of the period first and reads only the lines between them, which
lie together in the table. A B-tree on the time would take 107 MB and get slower with every change of an order's status, because the changed
rows move to the end of the table. The application never prepares this statement: one plan for all periods would look up the lines of every
order one by one, about a million pages for a month. A week now takes 0.7 s instead of 10 s; a quarter is
still slow, 15 s instead of 27 s: [INV-05](investigations/05-top-products.md).

**A product's newest reviews:** the time belongs to the index because of the popular products. One of them has 21,000 reviews, and an index on
the product alone would read all of them to find the newest 10. The review's own number, which decides between two reviews of the same moment,
is left out: it would save less than one page per call and take 9 MB more. An index that also holds the texts is not possible: PostgreSQL
refuses entries of more than 2,704 bytes, and a review may have 5,000 characters: [INV-08](investigations/08-lookups.md).

**A customer by email:** the index holds the address in small letters, because the application compares it that way; an index on the address
as it is stored is not used. It is unique, so nobody can have a second account whose address differs only in capitals. A hash index would
read two pages less, but can't enforce that: [INV-08](investigations/08-lookups.md).

**No primary key on `events`** ([0015](../db/migrations/0015_events_without_key.sql)): no statement looks an event up by its number and no
table points to it, but its key took 321 MB, and every new event had to be written into it: one of 3 pages and a third of the WAL. The
database still gives every event the next number; only its uniqueness is no longer enforced. Which statement reads which index, and what
each one adds to a write: [INV-06](investigations/06-index-review.md).

## Views

| View | Type | Contents |
|---|---|---|
| `v_order_summary` | Plain, always current | One row per order with the customer, the number of lines and items, and the amount paid |
| `mv_product_rating` | Materialized | Number of reviews and average rating per product |
| `mv_daily_sales` | Plain | The table `daily_sales` under its former name, for older versions of the app |

A materialized view is as old as its last refresh. This one has a unique index, so `refresh materialized view concurrently` is possible:
readers are not blocked.

## Calculated tables

Two tables hold what would be too expensive to calculate for every request. They have no foreign keys and are not in the diagram: every row can
be calculated again from the orders. The application may only read them.

| Table | Contents | Primary key |
|---|---|---|
| `daily_sales` | Orders, units and revenue per day and category, without cancelled and returned orders | `(day, category_id)` |
| `top_products_lists` | The 100 products with the highest revenue of a period, as the report calculates them, and when that was done | `(start_day, end_day, rank)` |

Both hold finished days only, in UTC. The [daily upkeep](adr/0005-database.md#daily-upkeep) fills them on weekday mornings and refreshes
`mv_product_rating` ([0019](../db/migrations/0019_daily_upkeep.sql)). `daily_sales` was a materialized view before: PostgreSQL calculates such a view
always in full, 1.4 GB read, while only the last 35 days can still change much.

## Schemas and roles

| Schema | Contents |
|---|---|
| `shop` | The tables and views above |
| `ops` | `size_history`: size and use of every table and index, one set of rows per snapshot. One is taken every weekday evening ([ADR-0005](adr/0005-database.md#size-history)); the dashboard *Storage and indexes* shows them |
| `gen` | Settings and progress of the data generator |

| Role (cannot log in) | May |
|---|---|
| `app_rw` | Read and write data in `shop`; not change tables |
| `app_ro` | Read `shop` and `ops` |
| `obs_monitor` | Read server statistics (`pg_monitor`) and `ops`; no table data in `shop` |

The application's login `shop_app` is a member of `app_rw` ([ADR-0006](adr/0006-application-database-login.md)); the database exporter's
login `shop_monitor`, which Grafana uses too, is a member of `obs_monitor`, limited to 4 connections and 5 s per statement ([ADR-0009](adr/0009-metrics-prometheus-grafana.md)).

## Generated data

The [generator](../db/seed/functions.sql) runs inside the database, so nothing is uploaded. Every value comes from a hash of the row number and a
seed, so the same seed always gives the same data, and an interrupted load continues where it stopped.

| Property | How it is uneven |
|---|---|
| Customers | 5 of 500,000 get about 10% of all orders, reviews and known visits; the others share the rest unevenly |
| Products | A tenth of the 100,000 products is sold in almost half of the order lines |
| Order status | See the table below; only the newest 5% of the orders can still be open |
| Time | 2 years (2024-11-01 to 2026-11-01), denser towards the end; rows are stored in time order |
| Missing values | 20% of the customers never logged in, 30% of the sessions are anonymous |
| Email | 10% are written with capital letters |
| Ratings | 55% five stars, few in the middle |

Order status, counted after the full load:

| Status | Orders | Share |
|---|---|---|
| delivered | 4,900,801 | 98.02% |
| cancelled | 49,695 | 0.99% |
| returned | 19,662 | 0.39% |
| shipped | 14,820 | 0.30% |
| paid | 10,016 | 0.20% |
| pending | 5,006 | 0.10% |

## Size baseline

Measured on 2026-11-25, directly after the full load, before any additional index. Row counts are PostgreSQL's own estimates.

| Table | Rows | Table | Its index | Table bytes per row |
|---|---|---|---|---|
| `events` | 15.0 million | 1465 MB | 321 MB | 102 |
| `order_items` | 15.0 million | 977 MB | 451 MB | 68 |
| `orders` | 5.0 million | 403 MB | 107 MB | 85 |
| `payments` | 5.0 million | 372 MB | 107 MB | 78 |
| `reviews` | 1.0 million | 142 MB | 21 MB | 149 |
| `customers` | 500,000 | 43 MB | 11 MB | 90 |
| `products` | 100,000 | 25 MB | 2 MB | 262 |
| `inventory` | 100,000 | 5 MB | 2 MB | 53 |
| `categories` | 200 | 56 kB | 16 kB | |
| `mv_daily_sales` | 138,701 | 10 MB | 3 MB | 72 |
| `mv_product_rating` | 99,016 | 5 MB | 2 MB | 53 |

The tables hold 41.7 million rows. The whole database is **4484 MB**, of which indexes take 23%. That is more than four times the instance's
memory (1 GB), so large queries have to read from disk. `order_items_pkey` is the largest index, although `events` has as many rows,
because it has two columns. The index of `events` was its primary key, which a later migration removed; `mv_daily_sales` became the table
`daily_sales`.

The load took 31 minutes in two runs and used almost all CPU credits of the instance (20 before, less than 1 after).

## Limits
- **`sku` is not unique in the database.** A unique constraint would add an index. The generator creates no duplicates, and the application
  adds no products.
- **Nothing refuses an event number that is used twice.** The database numbers the events itself, so it takes a number set by hand, or a
  sequence set back. The generator never sets it back.
- **Most foreign keys have no index on the referencing side** (`orders.customer_id` has one): deleting a customer or a product still
  scans large tables.
- **Nothing in the database keeps `orders.total` equal to the sum of its lines;** the application has to.
- **The calculated tables and `mv_product_rating` are as old as the last weekday morning.** A return or cancellation of an order older than 35 days
  doesn't reach `daily_sales` by itself.

## Validation

| Check | Result |
|---|---|
| Migrations on an empty PostgreSQL 18.7, twice; a changed and a failing migration; one without a transaction that fails halfway, runs again, or meets another run | A second run changes nothing; a changed file is refused; a failing file leaves nothing behind, or isn't recorded and runs again; the second of two runs stops at once |
| Tables, roles and views ([tests](../db/tests/schema.sql)) | Pass |
| Generated data, small size ([checks](../db/seed/checks.sql)): totals, skew, time order, repeatability, continuing after a stop | Pass |
| Deliberate mistakes in the SQL and in the migration script ([list](../db/tests/break_it.py)) | 106 of 106 caught |
| Full load on RDS | All batches loaded, no error in the database log; order status as designed |

## Outcome and further improvements
The schema and the data are in place, and the baseline gives every later index and growth figure something to compare with.
Recommended improvement: partition `events` by month.
