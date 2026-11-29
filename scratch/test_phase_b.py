import json
import copy
import sys
import os
# Ensure project root is on the path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.product_comparison_service import ProductComparisonService
from services.datablue_service import DataBlueService
from services.priceinindia_service import PriceInIndiaService

# Helper to force a provider failure
def force_failure_on_datablue_amazon(service: DataBlueService):
    original = service.search_amazon
    def failing(*args, **kwargs):
        raise RuntimeError("Simulated DataBlue Amazon failure")
    service.search_amazon = failing
    return original

# Helper to inject duplicate entries from PriceInIndia
def duplicate_priceinindia_results(service: PriceInIndiaService):
    original = service.search
    def duplicate(keyword, limit=5):
        # Return two identical entries for the same store
        base = original(keyword, limit)
        if base:
            dup = copy.deepcopy(base[0])
            # Ensure same store_name and product info to be considered duplicate
            base.append(dup)
        return base
    service.search = duplicate
    return original

def run_test():
    print("=== Phase B – Product Comparison Service Test (mock data) ===")
    pcs = ProductComparisonService()

    # 1️⃣ Normal combine (no failures, no dupes) – just to see output
    result = pcs.compare("smartphone", limit=2)
    print("\n-- Normal combined result (no forced failures) --")
    print(json.dumps(result, indent=2, default=str))

    # 2️⃣ Simulate DataBlue Amazon failure – should still get Flipkart + PriceInIndia
    print("\n-- Simulating DataBlue Amazon failure --")
    original_amazon = force_failure_on_datablue_amazon(pcs.datablue)
    result_fail = pcs.compare("smartphone", limit=2)
    print(json.dumps(result_fail, indent=2, default=str))
    # restore method
    pcs.datablue.search_amazon = original_amazon

    # 3️⃣ Simulate duplicate entries from PriceInIndia – should be deduped
    print("\n-- Simulating duplicate entries from PriceInIndia --")
    original_pi = duplicate_priceinindia_results(pcs.priceinindia)
    result_dupes = pcs.compare("smartphone", limit=2)
    print(json.dumps(result_dupes, indent=2, default=str))
    # restore
    pcs.priceinindia.search = original_pi

    # 4️⃣ Verify sorting: prices should be ascending, invalid/missing at end
    print("\n-- Verifying price sorting (mock data includes valid prices) --")
    sorted_prices = [item["price"] for item in result["sorted_by_price"]]
    print("Sorted price list:", sorted_prices)

if __name__ == "__main__":
    run_test()
