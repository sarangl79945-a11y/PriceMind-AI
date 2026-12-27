# Phase C3 – External Product-Search Integration Plan

**Project:** PriceMind AI  
**Phase:** C3 (follows Phase C2 – Database Writer)  
**Status:** PLANNED – not yet implemented  
**Date prepared:** 2026-11-30

---

## What was completed in Phase C2

| Deliverable | File | Status |
|---|---|---|
| Database writer | `services/db_writer.py` | ✅ Created |
| Writer unit tests | `tests/test_db_writer.py` | ✅ Created, 19/19 pass |
| Existing mapper tests | `scratch/test_db_mapping.py` | ✅ All 12 still pass |

---

## Goal of Phase C3

Connect PriceMind AI to a real, authorized third-party product-search or
price-comparison service so that live (or near-live) product data flows into
the database instead of mock data.

The integration must remain **modular**: the Flask routes, the database writer,
the database mapper, and the product-comparison aggregator must require
**zero changes** to swap or add a provider.

---

## Chosen integration target: PriceInIndia MCP server

A stub for this service already exists in `services/priceinindia_service.py`.
It references the endpoint `https://mcp.priceinindia.website/mcp` and is
wired to fall back to mock data when the MCP client library is unavailable.

### What must be verified before implementing

> [!IMPORTANT]
> Do **not** write real integration code until every item below is confirmed.

1. **Is `https://mcp.priceinindia.website/mcp` a live, authorized endpoint?**  
   Visit the official PriceInIndia website and developer documentation to
   confirm the endpoint URL, the protocol version (MCP / JSON-RPC), and any
   authentication requirements.

2. **Is there an official Python client, SDK, or pip package?**  
   Check whether `google.antigravity.mcp.MCPClient` is the correct import
   path, or if the project should use a different client library.

3. **What is the exact JSON-RPC request schema?**  
   Confirm the method name (`search`?), required parameters (`query`, `limit`?),
   and the response shape (`result.items[]`?).

4. **What fields does each result item contain?**  
   Map the real response fields to the PriceMind AI normalized schema
   (`product_name`, `brand`, `store_name`, `price`, `product_url`, `image_url`).

5. **Are there usage limits, rate limits, or costs?**  
   Document these so the integration code can respect them.

6. **What retailers does it cover?**  
   Confirm whether Amazon, Flipkart, Croma, and Reliance Digital are all
   returned, and whether `store_name` values match `VALID_RETAILERS` in
   `services/db_mapper.py`.

---

## Alternative: DataBlue SDK

A stub also exists in `services/datablue_service.py`. It already shows how
the DataBlue SDK would be used for Amazon and Flipkart. If DataBlue is
preferred over PriceInIndia:

1. Obtain a DataBlue API key (store in `.env` as `DATABLUE_API_KEY`).
2. Install the `datablue` Python package (add to `requirements.txt`).
3. Test the `DataBlueService.search_amazon` and `search_flipkart` methods
   with a real key.
4. Confirm the normalized field names match the mapper's schema.

---

## Planned C3 implementation steps (after verification)

### Step C3-1 – Confirm interface

- Read official documentation for the chosen service.
- Record the confirmed endpoint, auth mechanism, and response schema in a
  `PhaseC3_Integration_Notes.md` file.
- Do **not** write any new code at this step.

### Step C3-2 – Create a real `search` implementation

- Update `services/priceinindia_service.py` (or the relevant service file) to
  make a real request using the confirmed client library.
- Keep the mock fallback intact so tests continue to pass without credentials.
- Store the API key / endpoint in `.env`; never hard-code it.

### Step C3-3 – Add `_normalize` mapping

- Update the `_normalize` method to map the real response fields to the
  PriceMind AI schema.
- Ensure `store_name` values match `VALID_RETAILERS` in `db_mapper.py`.
- Add any missing stores to `VALID_RETAILERS` and to the `stores` DB table
  via a migration/seed script.

### Step C3-4 – End-to-end dry run

Run:

```python
from services.product_comparison_service import ProductComparisonService
from services.db_mapper import map_normalized_result
from services.db_writer import write_product_price

svc = ProductComparisonService()
results = svc.compare("Samsung Galaxy S24", limit=3)

for item in results["combined"]:
    mapped = map_normalized_result(item)
    write_product_price(mapped, dry_run=True)   # no DB changes
```

Verify that:
- Real product names and prices appear (not mock data).
- No `ValueError` from the mapper.
- The dry-run log shows the correct SQL plan.

### Step C3-5 – Live DB write (gated behind a feature flag)

Add an environment variable `ENABLE_LIVE_DB_WRITES=1` (default: `0`).  
Only call `write_product_price(mapped, dry_run=False)` when the flag is set.  
Run with a test MySQL instance first; never test against production data.

### Step C3-6 – Tests

Add integration tests in `tests/test_priceinindia_service.py`:
- Mock the HTTP/MCP call.
- Assert that real response shapes are normalized correctly.
- Assert that the full pipeline (service → mapper → writer) works end-to-end
  with a mocked DB connection.

---

## Files that will be created or modified in C3

| File | Action | Reason |
|---|---|---|
| `services/priceinindia_service.py` | Modify | Replace mock with real MCP/API call |
| `PhaseC3_Integration_Notes.md` | Create | Document verified API details |
| `tests/test_priceinindia_service.py` | Create | Integration tests with mocked HTTP |
| `.env.example` | Modify | Add `PRICEININDIA_*` / `DATABLUE_API_KEY` entries |
| `requirements.txt` | Modify | Add SDK package once confirmed |

> [!WARNING]
> Do **not** modify `services/db_writer.py`, `services/db_mapper.py`,
> `database.py`, or any Flask route in `app.py` during Phase C3.
> Those layers are complete and stable.

---

## Files that must NOT be touched in C3

- `database.py`
- `services/db_mapper.py`
- `services/db_writer.py`
- `app.py`
- All existing templates
- All existing test files

---

## Summary of open questions before C3 can start

1. Is PriceInIndia's MCP endpoint live and publicly accessible?
2. What Python client library/package should be used?
3. What is the confirmed JSON-RPC method name and parameter schema?
4. Do the returned `store_name` values match PriceMind AI's `VALID_RETAILERS`?
5. Is DataBlue preferred over PriceInIndia (or should both be used)?
6. Are there rate-limit or cost constraints to consider?

**Recommendation:** Answer questions 1–4 by reading official documentation
before writing any code for Phase C3.
