import json, sys, os
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from services.datablue_service import DataBlueService
from services.priceinindia_service import PriceInIndiaService

# Instantiate services (they will use mock data because no credentials / MCP client)

db_service = DataBlueService()
pi_service = PriceInIndiaService()

keyword = "smartphone"
limit = 2

# Run mock searches
amazon_results = db_service.search_amazon(keyword, limit)
flipkart_results = db_service.search_flipkart(keyword, limit)
priceinindia_results = pi_service.search(keyword, limit)

# Combine for display
output = {
    "amazon": amazon_results,
    "flipkart": flipkart_results,
    "priceinindia": priceinindia_results,
}
print(json.dumps(output, indent=2))
