"""scratch/dry_run_insert.py
Dry‑run utility that shows *what* would be written to the database for the
mock comparison results produced by ``services/product_comparison_service``.

The script:
  1. Calls ``ProductComparisonService.compare`` with a sample keyword.
  2. For each entry in the combined results it runs the pure‑Python mapper
     (services.db_mapper.map_normalized_result).
  3. Prints a human‑readable plan – lookup/creation of product, lookup of
     retailer, and insertion or update of the price record.

No MySQL connection is performed and no SQL is executed.  All output is
clearly labelled as a *DRY RUN*.
"""

"""scratch/dry_run_insert.py
Dry‑run utility that shows *what* would be written to the database for the
mock comparison results produced by ``services/product_comparison_service``.

The script:
  1. Calls ``ProductComparisonService.compare`` with a sample keyword.
  2. For each entry in the combined results it runs the pure‑Python mapper
     (services.db_mapper.map_normalized_result).
  3. Prints a human‑readable plan – lookup/creation of product, lookup of
     retailer, and insertion or update of the price record.

No MySQL connection is performed and no SQL is executed.  All output is
clearly labelled as a *DRY RUN* and marked as mock data.
"""

import json
import sys
import os
from typing import List

# Ensure the project root is on ``sys.path`` so that imports work when the
# script is executed from the ``scratch`` directory.
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.append(PROJECT_ROOT)

from services.product_comparison_service import ProductComparisonService
from services.db_mapper import map_normalized_result, MappedProduct, VALID_RETAILERS, product_lookup_key


def dry_run(keyword: str = "smartphone", limit: int = 2) -> None:
    print("=== DRY RUN – PriceMind AI Database Mapping ===")
    print("MOCK DATA – NOT REAL PRICES")
    print("No MySQL connection is made and no SQL is executed.\n")
    pcs = ProductComparisonService()
    comparison = pcs.compare(keyword, limit=limit)
    combined: List[dict] = comparison.get("combined", [])

    for idx, entry in enumerate(combined, start=1):
        print(f"--- Entry #{idx} ---")
        try:
            mapped: MappedProduct = map_normalized_result(entry)
        except ValueError as exc:
            print(f"[ERROR] Validation failed: {exc}")
            continue

        # 1️⃣ Product lookup / creation – use reusable key helper
        prod_key = product_lookup_key(mapped.product_name, mapped.brand)
        print(
            f"[PRODUCT] Would look up product by name+brand key: {prod_key}\n"
            "          If not found, a new product row would be INSERTED."
        )

        # 2️⃣ Retailer lookup
        store = mapped.store_name
        print(f"[RETAILER] Would look up retailer '{store}'.")

        # 3️⃣ Price record handling – we only show the mock price, not a "current" price
        print(
            f"[PRICE] Would INSERT price record for product '{mapped.product_name}' "
            f"at retailer '{store}' with mock price {mapped.price} INR."
        )
        print(f"        Product URL: {mapped.product_url or '(none)'}")
        print(f"        Image URL:   {mapped.image_url or '(none)'}\n")

    print("=== END OF DRY RUN ===")


if __name__ == "__main__":
    # Allow an optional keyword argument from the command line.
    kw = sys.argv[1] if len(sys.argv) > 1 else "smartphone"
    dry_run(keyword=kw, limit=2)

import sys
import os
from typing import List

# Ensure the project root is on ``sys.path`` so that imports work when the
# script is executed from the ``scratch`` directory.
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.append(PROJECT_ROOT)

from services.product_comparison_service import ProductComparisonService
from services.db_mapper import map_normalized_result, MappedProduct, VALID_RETAILERS


def dry_run(keyword: str = "smartphone", limit: int = 2) -> None:
    print("=== DRY RUN – PriceMind AI Database Mapping ===\n")
    pcs = ProductComparisonService()
    comparison = pcs.compare(keyword, limit=limit)
    combined: List[dict] = comparison.get("combined", [])

    for idx, entry in enumerate(combined, start=1):
        print(f"--- Entry #{idx} ---")
        try:
            mapped: MappedProduct = map_normalized_result(entry)
        except ValueError as exc:
            print(f"[ERROR] Validation failed: {exc}")
            continue

        # 1️⃣ Product lookup / creation
        prod_key = (mapped.product_name.lower(), (mapped.brand or "").lower())
        print(
            f"[PRODUCT] Would look up product by name+brand: {prod_key}\n"
            f"          If not found, a new product row would be INSERTED."
        )

        # 2️⃣ Retailer lookup
        store = mapped.store_name
        if store in VALID_RETAILERS:
            print(f"[RETAILER] Would look up retailer '{store}'.")
        else:
            # This should never happen because the mapper validates retailers.
            print(f"[RETAILER] UNKNOWN retailer '{store}' – would raise error in real run.")

        # 3️⃣ Price record handling
        print(
            f"[PRICE] Would {'UPDATE' if False else 'INSERT'} price record for product "
            f"'{mapped.product_name}' at retailer '{store}' with price {mapped.price} INR."
        )
        print(f"        Product URL: {mapped.product_url or '(none)'}")
        print(f"        Image URL:   {mapped.image_url or '(none)'}\n")

    print("=== END OF DRY RUN ===")


if __name__ == "__main__":
    # Allow an optional keyword argument from the command line.
    kw = sys.argv[1] if len(sys.argv) > 1 else "smartphone"
    dry_run(keyword=kw, limit=2)
