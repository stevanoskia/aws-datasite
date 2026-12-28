# INV-09: Which column comes first, and which conditions can use an index?

**Result:** the shop's indexes on `orders` have their columns in the right order, and no index was added. The other order looks just as good for the
largest customers, but reads the whole table for customers with few orders. A condition that calculates with the column, or changes its type, can't use the index at all.
A GIN index would help the product search only for rare words and words that no product has, which the shop's traffic doesn't ask for.

- **Measured:** 2026-12-28, PostgreSQL 18.7, on a copy of the data in the pipeline. The shop's database was not touched
- **Question:** how the choice of columns, their order and the way a condition is written decide whether an index is used
- **Copy:** the generator makes the same rows as in the shop from the same seed: 5 million orders (51,520 pages), 100,000 products (3,193 pages). The trial is
  [`10-column-order.sh`](../../db/investigations/10-column-order.sh), run by the `db` workflow. Pages, WAL and sizes carry over to the server; times don't
- **Pages** are visits, in memory or from disk, for one call. "Whole table" means 51,520 to 51,800 pages for the orders

## 1. The customer first, or the date first
Both indexes have the same two columns and the same size, 150 MB. The first one is the shop's ([INV-01](01-order-history.md)).

| Question | No index | `(customer_id, created_at)` | `(created_at, customer_id)` |
|---|---|---|---|
| Newest 20 orders, customer with 99,460 orders | Whole table | 24 | 30 |
| Newest 20 orders, customer with 688 orders | Whole table | **36** | Whole table |
| Newest 20 orders, customer with 11 orders | Whole table | **26** | Whole table |
| September of the customer with 99,460 orders | Whole table | 2,288 | 3,252 |
| September of the customer with 688 orders (45 orders) | Whole table | **51** | 1,034 |
| All orders of a week (59,443) | Whole table | Whole table | 838 |
| WAL per new order | 172 bytes | 246 bytes | 247 bytes |

- **The largest customer hides the difference.** Every 50th order is theirs, so walking back through all orders by date finds 20 of them at once. For a customer with 11
  orders the same walk would never find 20 and go through all orders, so PostgreSQL reads the table instead. A test with one large customer would have accepted
  the wrong index.
- **The column compared with `=` comes first, the range after it.** With the customer first, the 45 orders of a month lie side by side in the index. With the date
  first, PostgreSQL walks through the entries of all 252,700 orders of that month and picks out 45.

  ```text
  (customer_id, created_at)                                     (created_at, customer_id)
  Index Scan using customer_date on orders (rows=45.00)         Index Scan using date_customer on orders (rows=45.00)
    Index Cond: customer_id = 6 AND created_at >= …               Index Cond: created_at >= … AND customer_id = 6
    Buffers: shared hit=42 read=9                                 Buffers: shared hit=1025 read=9
  ```
  Both plans show the same condition as `Index Cond`. Only the pages tell them apart.
- **The week doesn't need the second index.** The BRIN index on the date that the shop already has ([INV-05](05-top-products.md)) answers it with 649
  pages and takes 32 kB instead of 150 MB.
- **Near the limit the plan can change.** For the customer with 688 orders, another run of the trial used the date-first index and read 757 pages. `ANALYZE` takes a random
  sample, and the estimate for this customer (28 orders) is far from the truth.

## 2. No condition on the first column
Since version 18, PostgreSQL can use an index although the question says nothing about its first column: it enters the index once or twice for each value of that
column (skip scan). "Entered" is `Index Searches` in the plan.

| Index on `orders` | Size | Orders of a day (8,489) | Entered | 20 oldest pending orders |
|---|---|---|---|---|
| None | – | Whole table | – | Whole table |
| `(created_at)` | 107 MB | **115** | 1 | 61,975 |
| `(created_at, status)` | 193 MB | 132 | 1 | 23,429 |
| `(status, created_at)`, 6 statuses | 193 MB | **504** | 13 | **22** |
| `(customer_id, created_at)`, 500,000 customers | 150 MB | Whole table | – | Whole table |

- **It works with few different values.** With the status first, the orders of a day cost 504 pages instead of the whole table: four times as many as with an
  index on the date alone, but without a second index.
- **It does nothing with many.** With the customer first PostgreSQL would have to enter the index 500,000 times, so it reads the table.
- So the old rule still holds for the shop's customer index: it only helps questions that name a customer.
- **An index can be worse than none.** With `(created_at)` alone, the search for pending orders walks through the orders from the oldest on and reads 61,975
  pages, more than the table has. Only 0.1 % are pending, and in this data all of them are among the newest 5 %.

## 3. The same question, written differently
With the shop's three indexes on `orders`: `(customer_id, created_at)`, the partial one `(status, created_at, id) where status <> 'delivered'`, and BRIN `(created_at)`.

| Question | Condition | Pages |
|---|---|---|
| Orders of a day | `created_at >= '2026-10-07' and created_at < '2026-10-08'` | **265** |
| | `created_at::date = '2026-10-07'` | Whole table |
| Newest 20 orders of a customer | `customer_id = 6` | **36** |
| | `customer_id = 6::numeric` | Whole table |
| 20 oldest pending orders | `status = 'pending'` | **13** |
| | `lower(status) = 'pending'` | Whole table |
| 20 oldest open orders | Each status apart, 20 of each, then the oldest of these | **15** |
| | `status in ('pending', 'paid', 'shipped')` | 7,442 |
| | `status not in ('delivered', 'cancelled', 'returned')` | 40,018 |
| 20 oldest pending or delivered orders | `status in ('pending', 'delivered')` | Whole table |

For the day, the customer and the open orders, the trial checked that each way of writing it gives the same rows.

- **A calculation on the column hides it from the index.** The index holds `created_at`, not `created_at::date`. The calculation belongs on the other side.
- **A different type does the same, without a word in the statement.** PostgreSQL turns the column into the wider type and compares then: the plan says
  `Filter: ((customer_id)::numeric = '6'::numeric)`. The driver chooses the type. The app sends whole numbers as integers, which fit; a Python
  `Decimal` would arrive as `numeric`.
- **A list of values loses the order.** The index holds each status sorted by date, but not three of them together. So PostgreSQL fetches all 29,842 open orders and
  sorts them to return 20. Asked for each status apart, it stops after a few rows of each:

  ```text
  Limit (rows=20.00)
    ->  Merge Append (rows=20.00)
          ->  Limit  ->  Index Scan using open_orders on orders   Index Cond: (status = 'pending')   rows=2.00
          ->  Limit  ->  Index Scan using open_orders on orders   Index Cond: (status = 'paid')      rows=6.00
          ->  Limit  ->  Index Scan using open_orders on orders   Index Cond: (status = 'shipped')   rows=14.00
  ```
- **Saying what is wanted beats saying what isn't.** `not in` can't jump to a status, so it goes through the whole partial index, including the 69,357 cancelled and
  returned orders.
- **A partial index only answers questions that lie inside its condition.** One value outside it, here `delivered`, and it is of no use ([INV-03](03-orders-by-status.md)).

The app's statements already use the fast forms: ranges for the dates, plain columns, and one status per call.

## 4. The product search
The search looks for a part of the name (`ilike '%word%'`), optionally with attributes (`attributes @> …`), and returns the first 20 products by number. A B-tree can't find a
part of a word; a GIN index can. For the name it holds all groups of three characters (`pg_trgm`), for the attributes every value.

| Search | Products found | No index | GIN on the name | GIN on the attributes |
|---|---|---|---|---|
| "lamp" | 4,263 | 28 | 30, not used | 30, not used |
| "lamp", teal | 441 | 223 | 226, not used | 226, not used |
| A product number | 1 | 3,199 | **14** | 3,230, not used |
| "sofa" | 0 | 3,196 | **8** | 3,227, not used |
| Two letters, "zq" | 0 | 3,196 | 3,227, not used | 3,227, not used |
| An exact weight | 23 | 3,262 | 3,293, not used | **95** |

| | No index | GIN on the name | GIN on the attributes, `jsonb_path_ops` | GIN on the attributes, default |
|---|---|---|---|---|
| Size | – | 5.0 MB | 1.2 MB | 1.5 MB |
| WAL per new product | 349 bytes | 6,867 bytes | 611 bytes | 791 bytes |
| Pages per new product | 4.1 | 70.5 | 14.2 | 26.2 |
| WAL per new price | 430 bytes | 5,076 bytes | 679 bytes | 858 bytes |

- **Common words don't need an index.** About every 23rd product is a lamp, so the search finds its 20 after a few pages and stops.
- **Rare ones do.** Without 20 hits the search reads all products to the end. On the test machine that took 41 ms, with the index 0.2 ms.
- **Fewer than three characters give the index nothing to look for.**
- **For the attributes, `jsonb_path_ops` is the better kind:** smaller, cheaper to write and fewer pages (95 against 115). It can only answer `@>`, which is all the app
  asks.
- **A GIN index makes writes expensive,** because one name becomes many entries. A new product writes 20 times as much. A new price does too, although the index doesn't
  contain the price: the pages of the table are full, so the changed row goes to another page and every index gets new entries.
- **No trap with prepared statements.** After five searches for "lamp", PostgreSQL still made a new plan for the product number and used the index. For the open orders this
  was different ([INV-03](03-orders-by-status.md)).

## 5. Decision: no change
| Candidate | Why not |
|---|---|
| `(created_at, customer_id)` on `orders` | Worse for every question about one customer; for periods the BRIN index is as good with 32 kB |
| `(status, created_at)` for all statuses | 193 MB for a question that the BRIN index answers with fewer pages; the open orders have their partial index |
| GIN on the product name | No request of the traffic gains from it. From 21 to 28 December the search answered 128,778 requests, with a median of 1.8 ms in the database and 95 % under 7.5 ms. The traffic searches for 12 common words |
| GIN on the attributes | The app filters by colour only, and every tenth product has the rarest colour |

An index that no statement reads still costs space and writes ([INV-06](06-index-review.md)).

## 6. The rules
1. Columns compared with `=` come first, then the column of the range or of the sort order.
2. Test an index with a small, a middle and a large value. One large value proves nothing.
3. Leave the column alone in a condition: no function, no cast, and a value of the same type.
4. A list of values together with `order by … limit` reads all matches. For a few values, ask for each apart.
5. The skip scan of version 18 saves an index only if the first column has few different values.
6. Compare the pages, not the word `Index Scan`: the 51 and the 1,034 pages above come from the same kind of plan.

## 7. Limits
- **The product index becomes worth it when people search for product numbers or rare words.** It would take 5 MB, and the app itself never adds or changes a product.
- **Write costs are measured with the GIN index kept up to date at once.** By default PostgreSQL collects new entries in a list first and sorts them in later, so the work comes in
  bursts instead.
- **Only two columns were compared.** With three or more, the same rule applies: `=` first, then the range.
- **For anyone who repeats this:** the trial writes rows, takes them back and runs `VACUUM`. By itself, `VACUUM` skips the indexes when only a few pages hold dead rows. The
  next question then read 199 pages instead of 24. The trial therefore uses `index_cleanup on`, and repeats a question after every write to see that nothing was left behind.

[Statements and their indexes](../../app/tests/integration/test_indexes.py) are tested before every deployment: a statement that no longer uses its index stops it.
