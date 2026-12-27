"""services/db_mapper.py
Pure‑Python mapper that validates and prepares normalized product data
for eventual insertion into the MySQL schema defined in ``database.py``.
No database connection is performed.
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Dict, Set, Tuple

# Retailers that are considered real stores in the PriceMind AI system.
# Provider names (DataBlue, PriceInIndia) are deliberately excluded.
VALID_RETAILERS: Set[str] = {
    "Amazon",
    "Flipkart",
    "Croma",
    "Reliance Digital",
}


@dataclass(frozen=True)
class MappedProduct:
    """Immutable representation of a product ready for DB insertion.

    ``price`` is stored as ``Decimal`` to match the MySQL ``DECIMAL(10,2)``
    column.
    """

    store_name: str
    product_name: str
    brand: str | None
    price: Decimal
    product_url: str | None
    image_url: str | None
    original_price: Decimal | None = None

    def as_dict(self) -> Dict[str, object]:
        """Return a plain ``dict`` – useful for building INSERT statements later."""
        return {
            "store_name": self.store_name,
            "product_name": self.product_name,
            "brand": self.brand,
            "price": self.price,
            "original_price": self.original_price,
            "product_url": self.product_url,
            "image_url": self.image_url,
        }


def _validate_price(value) -> Decimal:
    """Validate that ``value`` is a non‑negative, finite ``Decimal``.

    Accepts ``int``, ``float`` or a numeric ``str``.  Rejects booleans,
    ``NaN``, infinities, and any non‑numeric value.  Returns a ``Decimal``
    rounded to two decimal places (compatible with MySQL ``DECIMAL(10,2)``).
    """
    # Booleans are subclasses of int – reject them explicitly.
    if isinstance(value, bool):
        raise ValueError("Price must be a numeric value, not boolean")
    try:
        # Use ``str`` conversion to avoid binary‑float representation issues.
        price = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Price '{value}' is not a valid number") from exc
    # Decimal can represent infinities and NaN; reject them.
    if not price.is_finite():
        raise ValueError("Price must be a finite number")
    if price <= 0:
        raise ValueError("Price must be positive")
    # Ensure two decimal places for MySQL compatibility.
    return price.quantize(Decimal('0.01'))


def product_lookup_key(product_name: str, brand: str | None) -> Tuple[str, str]:
    """Return a normalized lookup key for a product.

    The key is a 2‑tuple ``(name, brand)`` where both elements are lower‑cased
    and stripped of surrounding whitespace.  ``brand`` may be ``None`` – in that
    case an empty string is used.
    """
    name_key = product_name.strip().lower()
    brand_key = (brand or "").strip().lower()
    return (name_key, brand_key)


def map_normalized_result(result: Dict[str, object]) -> MappedProduct:
    """Map a normalized product dict from ``product_comparison_service``.

    Parameters
    ----------
    result:
        Dictionary that contains at minimum the following keys (as emitted by
        ``ProductComparisonService``):

        - ``product_name``
        - ``brand`` (optional)
        - ``store_name``
        - ``price``
        - ``product_url`` (optional)
        - ``image_url`` (optional)

    Returns
    -------
    MappedProduct
        Validated and packaged data ready for DB persistence.

    Raises
    ------
    ValueError
        If any validation rule is violated.
    """
    # ----- product name -------------------------------------------------
    product_name = result.get("product_name")
    if not product_name or not str(product_name).strip():
        raise ValueError("Product name must be a non‑empty string")
    product_name = str(product_name).strip()

    # ----- brand --------------------------------------------------------
    brand = result.get("brand")
    if brand is not None:
        brand = str(brand).strip() or None

    # ----- store name ---------------------------------------------------
    store_name = result.get("store_name")
    if not store_name or not str(store_name).strip():
        raise ValueError("Store name must be provided")
    store_name = str(store_name).strip()
    if store_name not in VALID_RETAILERS:
        raise ValueError(
            f"Store '{store_name}' is not a recognised retailer (provider names are not allowed)"
        )

    # ----- price --------------------------------------------------------
    if "price" not in result:
        raise ValueError("Price field is missing")
    price = _validate_price(result["price"])  # may raise ValueError

    original_price = None
    if result.get("original_price") is not None:
        original_price = _validate_price(result["original_price"])
        if original_price <= price:
            original_price = None

    # ----- URLs (optional) -------------------------------------------------
    product_url = result.get("product_url")
    if product_url is not None:
        product_url = str(product_url).strip() or None

    image_url = result.get("image_url")
    if image_url is not None:
        image_url = str(image_url).strip() or None

    return MappedProduct(
        store_name=store_name,
        product_name=product_name,
        brand=brand,
        price=price,
        original_price=original_price,
        product_url=product_url,
        image_url=image_url,
    )
