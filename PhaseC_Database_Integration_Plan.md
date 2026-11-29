# Phase C – Database Integration Plan (Future Implementation)

**Purpose** – Outline how the normalized product data produced by
`services/product_comparison_service.py` will be persisted to the MySQL
schema defined in `database.py` once the project is ready to write to the
database.

---

## 1. Find or create the product record
1. Build a **lookup key** composed of the product name (case‑insensitive) and brand.
2. `SELECT product_id FROM products WHERE LOWER(product_name) = %s AND LOWER(brand) = %s`.
3. If the query returns a row, reuse that `product_id`.
4. If no row is found, `INSERT` a new product row with the columns:
   - `product_name`
   - `brand`
   - `category` (optional – can be `NULL`)
   - `image_url`
   The newly generated `product_id` (via `LAST_INSERT_ID()`) becomes the
   reference for the price record.

*Why this matters*: Guarantees a single canonical product entry even when the
same product appears from multiple providers.

---

## 2. Find the retailer (store) record
Retailer names are limited to the whitelist defined in
`services/db_mapper.VALID_RETAILERS` (e.g., **Amazon**, **Flipkart**, **Croma**,
**Reliance Digital**).
1. `SELECT store_id FROM stores WHERE store_name = %s`.
2. If the store does not exist – **create it** with:
   ```sql
   INSERT INTO stores (store_name, website_url) VALUES (%s, %s);
   ```
   (`website_url` can be `NULL` if unknown.)
   *Only real retailers are added – provider names such as **DataBlue** or
   **PriceInIndia** are never inserted.*

---

## 3. Insert or update the current price record
The table `product_prices` stores the **latest** price for a product at a
specific retailer.
1. Check whether a price row already exists for the (`product_id`, `store_id`) pair:
   ```sql
   SELECT price_id FROM product_prices WHERE product_id = %s AND store_id = %s;
   ```
2. **If a row exists** → `UPDATE product_prices SET price = %s, product_url = %s, last_updated = NOW() WHERE price_id = %s;`
3. **If no row exists** → `INSERT INTO product_prices (product_id, store_id, price, product_url) VALUES (%s, %s, %s, %s);`

### Duplicate‑record handling when no unique index exists
The current schema does **not** define a UNIQUE constraint on
`(product_id, store_id)`.  Consequently the application code must enforce the
lookup‑then‑insert/​update pattern described above; otherwise multiple rows for
the same pair could be created.

A future migration could add:
```sql
ALTER TABLE product_prices ADD UNIQUE KEY uq_product_store (product_id, store_id);
```
When that index exists, an `INSERT … ON DUPLICATE KEY UPDATE` statement would
be safe to use.  Until the index is added we must keep the explicit
SELECT‑then‑INSERT/UPDATE flow.

---

## 4. Preserving existing data
* Never delete rows – historical prices are stored in the separate
  `price_history` table, which can be populated by a background job that
  archives the current row before it is overwritten.
* All writes are scoped to the identified `product_id` and `store_id`; no
  other tables are touched.
* Errors (e.g., missing retailer, invalid price) are caught **before** any
  SQL is executed, ensuring that the database remains unchanged if validation
  fails.

---

## 5. Summary of the future write flow
1. **Validate** the normalized result with `services.db_mapper.map_normalized_result`.
2. **Lookup / create** product → obtain `product_id`.
3. **Lookup / create** retailer → obtain `store_id`.
4. **Upsert** price using the SELECT‑then‑INSERT/UPDATE pattern.
5. **(Optional)** Archive the previous price into `price_history` for audit.

When the above steps are implemented, the current dry‑run script can be
converted into the real writer by swapping the printed messages for the
corresponding SQL calls.
